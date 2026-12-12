import copy
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import ANY

import pytest
from fastapi import BackgroundTasks, HTTPException
from sqlalchemy import select

from app.models.circle import Circle, CircleMember
from app.models.issue import IssuePhase, IssueStatus
from app.models.master_delivery import MasterDelivery
from app.models.stage_assignment import StageAssignment
from app.models.track import RejectionMode
from app.services.circle_membership import (
    ASSIGNMENT_CANCEL_REASON_CIRCLE_MEMBERSHIP_REVOKED,
    revoke_circle_member_resource_access,
)
from app.workflow_defaults import DEFAULT_WORKFLOW_CONFIG
from app.workflow_engine import (
    _notify_assigned_reviewers,
    ASSIGNMENT_CANCEL_REASON_QUORUM_MET,
    ASSIGNMENT_CANCEL_REASON_REASSIGNED,
    ASSIGNMENT_CANCEL_REASON_SUPERSEDED,
    StepDef,
    assign_peer_reviewer_for_step,
    assign_reviewers,
    can_act,
    compute_reopen_resets,
    execute_delivery_confirm,
    execute_delivery_upload,
    execute_reopen,
    execute_transition,
    migrate_tracks_on_workflow_change,
    parse_workflow_config,
    settle_quorum_reached_review_tracks,
)


def test_parse_workflow_config_upgrades_v1_gate_steps(factory):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    album = factory.album(producer=producer, mastering_engineer=mastering)
    album.workflow_config = json.dumps(
        {
            "version": 1,
            "steps": [
                {
                    "id": "submitted",
                    "label": "Submitted",
                    "type": "gate",
                    "assignee_role": "producer",
                    "order": 0,
                    "transitions": {"accept": "peer_review"},
                },
                {
                    "id": "peer_review",
                    "label": "Peer Review",
                    "type": "review",
                    "assignee_role": "peer_reviewer",
                    "order": 1,
                    "transitions": {"pass": "__completed"},
                },
            ],
        }
    )

    parsed = parse_workflow_config(album)

    assert parsed["version"] == 2
    assert [step["type"] for step in parsed["steps"]] == ["approval", "review"]


def test_assign_reviewers_auto_falls_back_to_manual_when_pool_is_insufficient(
    monkeypatch,
    db_session,
    factory,
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=None)
    step = StepDef(
        id="peer_review",
        label="Peer Review",
        type="review",
        ui_variant="peer_review",
        assignee_role="peer_reviewer",
        order=1,
        transitions={"pass": "__completed"},
        assignment_mode="auto",
        reviewer_pool=[submitter.id, reviewer.id],
        required_reviewer_count=2,
    )
    notifications: list[dict] = []

    def capture_notify(_db, recipients, event_type, title, body, *_args, **kwargs):
        notifications.append({
            "recipients": list(recipients),
            "event_type": event_type,
            "title": title,
            "body": body,
            "kwargs": kwargs,
        })

    monkeypatch.setattr("app.workflow_engine.notify", capture_notify)

    assigned = assign_reviewers(db_session, album, track, step, BackgroundTasks(), actor=reviewer)

    assert assigned == []
    assert notifications == [{
        "recipients": [producer.id],
        "event_type": "reviewer_assignment_needed",
        "title": "需要手动指派评审人",
        "body": f"「{track.title}」已进入「同行评审」阶段，需要制作人手动指派评审人。",
        "kwargs": {
            "related_track_id": track.id,
            "background_tasks": ANY,
            "album_id": track.album_id,
            "webhook_context": {"actor_id": reviewer.id, "actor_name": reviewer.display_name},
        },
    }]


def test_assign_reviewers_auto_filters_non_circle_members(db_session, factory):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer = factory.user(username="circle_reviewer")
    outsider = factory.user(username="outsider")
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter],
    )
    track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=None)
    circle = Circle(
        name="Engine Circle",
        description=None,
        website=None,
        created_by=producer.id,
    )
    db_session.add(circle)
    db_session.commit()
    album.circle_id = circle.id
    db_session.add_all(
        [
            CircleMember(circle_id=circle.id, user_id=submitter.id, role="member"),
            CircleMember(circle_id=circle.id, user_id=reviewer.id, role="member"),
        ]
    )
    db_session.commit()
    step = StepDef(
        id="peer_review",
        label="Peer Review",
        type="review",
        ui_variant="peer_review",
        assignee_role="peer_reviewer",
        order=1,
        transitions={"pass": "__completed"},
        assignment_mode="auto",
        reviewer_pool=[outsider.id, reviewer.id],
        required_reviewer_count=1,
    )

    assigned = assign_reviewers(db_session, album, track, step)

    assert assigned == [reviewer.id]
    db_session.flush()
    assignments = db_session.scalars(
        select(StageAssignment).where(StageAssignment.track_id == track.id)
    ).all()
    assert [assignment.user_id for assignment in assignments] == [reviewer.id]


def test_assign_reviewers_fixed_assigns_all_non_submitter_reviewers(
    db_session,
    factory,
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer_a = factory.user(username="fixed_a")
    reviewer_b = factory.user(username="fixed_b")
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter, reviewer_a, reviewer_b],
    )
    track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=None)
    step = StepDef(
        id="peer_review",
        label="Peer Review",
        type="review",
        ui_variant="peer_review",
        assignee_role="peer_reviewer",
        order=1,
        transitions={"pass": "__completed"},
        assignment_mode="fixed",
        reviewer_pool=[reviewer_a.id, submitter.id, reviewer_b.id, reviewer_a.id],
        required_reviewer_count=3,
    )

    assigned = assign_reviewers(db_session, album, track, step)
    db_session.commit()

    assignments = db_session.scalars(
        select(StageAssignment).where(StageAssignment.track_id == track.id)
    ).all()
    assert assigned == [reviewer_a.id, reviewer_b.id]
    assert {assignment.user_id for assignment in assignments} == {reviewer_a.id, reviewer_b.id}
    assert all(assignment.status == "pending" for assignment in assignments)


def test_assign_reviewers_fixed_falls_back_to_manual_when_only_submitter_available(
    monkeypatch,
    db_session,
    factory,
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter])
    track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=None)
    step = StepDef(
        id="peer_review",
        label="Peer Review",
        type="review",
        ui_variant="peer_review",
        assignee_role="peer_reviewer",
        order=1,
        transitions={"pass": "__completed"},
        assignment_mode="fixed",
        reviewer_pool=[submitter.id],
        required_reviewer_count=1,
    )
    notifications: list[dict] = []

    def capture_notify(_db, recipients, event_type, title, body, *_args, **kwargs):
        notifications.append({
            "recipients": list(recipients),
            "event_type": event_type,
            "title": title,
            "body": body,
            "kwargs": kwargs,
        })

    monkeypatch.setattr("app.workflow_engine.notify", capture_notify)

    assigned = assign_reviewers(db_session, album, track, step, BackgroundTasks(), actor=producer)

    assert assigned == []
    assert notifications[0]["recipients"] == [producer.id]
    assert notifications[0]["event_type"] == "reviewer_assignment_needed"
    assert db_session.scalars(select(StageAssignment).where(StageAssignment.track_id == track.id)).all() == []


def test_fixed_review_requires_all_actual_assignees_before_final_decision(
    db_session,
    factory,
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer_a = factory.user(username="fixed_a")
    reviewer_b = factory.user(username="fixed_b")
    workflow_config = {
        "version": 2,
        "steps": [
            {
                "id": "peer_review",
                "label": "Peer Review",
                "type": "review",
                "ui_variant": "peer_review",
                "assignee_role": "peer_reviewer",
                "order": 0,
                "transitions": {"pass": "producer_gate"},
                "assignment_mode": "fixed",
                "reviewer_pool": [submitter.id, reviewer_a.id, reviewer_b.id],
                "required_reviewer_count": 1,
            },
            {
                "id": "producer_gate",
                "label": "Producer Gate",
                "type": "approval",
                "ui_variant": "producer_gate",
                "assignee_role": "producer",
                "order": 1,
                "transitions": {"approve": "__completed"},
            },
        ],
    }
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter, reviewer_a, reviewer_b],
        workflow_config=workflow_config,
    )
    track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=None)
    step = parse_workflow_config(album)["steps"][0]
    assign_peer_reviewer_for_step(
        db_session,
        album,
        track,
        StepDef(
            id=step["id"],
            label=step["label"],
            type=step["type"],
            ui_variant=step["ui_variant"],
            assignee_role=step["assignee_role"],
            order=step["order"],
            transitions=step["transitions"],
            assignment_mode=step["assignment_mode"],
            reviewer_pool=step["reviewer_pool"],
            required_reviewer_count=step["required_reviewer_count"],
        ),
    )
    db_session.commit()

    execute_transition(db_session, album, track, reviewer_a, "pass", BackgroundTasks())
    assert track.status == "peer_review"

    execute_transition(db_session, album, track, reviewer_b, "pass", BackgroundTasks())
    assert track.status == "producer_gate"


def test_fixed_review_allows_producer_as_assigned_reviewer(
    db_session,
    factory,
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer = factory.user(username="fixed_member")
    workflow_config = {
        "version": 2,
        "steps": [
            {
                "id": "intake",
                "label": "Intake",
                "type": "approval",
                "ui_variant": "intake",
                "assignee_role": "producer",
                "order": 0,
                "transitions": {"accept": "peer_review"},
            },
            {
                "id": "peer_review",
                "label": "Peer Review",
                "type": "review",
                "ui_variant": "peer_review",
                "assignee_role": "peer_reviewer",
                "order": 1,
                "transitions": {"pass": "producer_gate"},
                "assignment_mode": "fixed",
                "reviewer_pool": [producer.id, submitter.id, reviewer.id],
                "required_reviewer_count": 2,
            },
            {
                "id": "producer_gate",
                "label": "Producer Gate",
                "type": "approval",
                "ui_variant": "producer_gate",
                "assignee_role": "producer",
                "order": 2,
                "transitions": {"approve": "__completed"},
            },
        ],
    }
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter, reviewer],
        workflow_config=workflow_config,
    )
    track = factory.track(album=album, submitter=submitter, status="intake", peer_reviewer=None)

    execute_transition(db_session, album, track, producer, "accept", BackgroundTasks())

    assignments = db_session.scalars(
        select(StageAssignment)
        .where(
            StageAssignment.track_id == track.id,
            StageAssignment.stage_id == "peer_review",
        )
        .order_by(StageAssignment.user_id.asc())
    ).all()
    assert track.status == "peer_review"
    assert track.peer_reviewer_id == producer.id
    assert [(item.user_id, item.status) for item in assignments] == [
        (producer.id, "pending"),
        (reviewer.id, "pending"),
    ]

    execute_transition(db_session, album, track, producer, "pass", BackgroundTasks())
    assert track.status == "peer_review"
    execute_transition(db_session, album, track, reviewer, "pass", BackgroundTasks())
    assert track.status == "producer_gate"


def test_execute_reopen_to_fixed_review_reopens_target_assignments(
    db_session,
    factory,
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer_a = factory.user(username="fixed_a")
    reviewer_b = factory.user(username="fixed_b")
    workflow_config = {
        "version": 2,
        "steps": [
            {
                "id": "peer_review",
                "label": "Peer Review",
                "type": "review",
                "ui_variant": "peer_review",
                "assignee_role": "peer_reviewer",
                "order": 0,
                "transitions": {"pass": "producer_gate"},
                "assignment_mode": "fixed",
                "reviewer_pool": [submitter.id, reviewer_a.id, reviewer_b.id],
                "required_reviewer_count": 1,
            },
            {
                "id": "producer_gate",
                "label": "Producer Gate",
                "type": "approval",
                "ui_variant": "producer_gate",
                "assignee_role": "producer",
                "order": 1,
                "transitions": {"approve": "__completed"},
            },
        ],
    }
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter, reviewer_a, reviewer_b],
        workflow_config=workflow_config,
    )
    track = factory.track(
        album=album,
        submitter=submitter,
        status="completed",
        peer_reviewer=reviewer_a,
        workflow_cycle=1,
    )
    now = datetime.now(timezone.utc)
    old_a = StageAssignment(
        track_id=track.id,
        stage_id="peer_review",
        user_id=reviewer_a.id,
        status="completed",
        decision="pass",
        assigned_at=now,
        completed_at=now,
    )
    old_b = StageAssignment(
        track_id=track.id,
        stage_id="peer_review",
        user_id=reviewer_b.id,
        status="completed",
        decision="pass",
        assigned_at=now,
        completed_at=now,
    )
    db_session.add_all([old_a, old_b])
    db_session.commit()
    old_assignment_ids = {old_a.id, old_b.id}

    execute_reopen(db_session, album, track, producer, "peer_review")
    db_session.commit()
    db_session.refresh(track)

    assignments = db_session.scalars(
        select(StageAssignment)
        .where(
            StageAssignment.track_id == track.id,
            StageAssignment.stage_id == "peer_review",
        )
        .order_by(StageAssignment.id.asc())
    ).all()
    old_assignments = [assignment for assignment in assignments if assignment.id in old_assignment_ids]
    active_assignments = [
        assignment
        for assignment in assignments
        if assignment.status in ("pending", "completed")
    ]

    assert track.status == "peer_review"
    assert track.peer_reviewer_id == reviewer_a.id
    assert old_assignments == active_assignments
    assert len(active_assignments) == 2
    assert {item.id for item in active_assignments} == old_assignment_ids
    assert {item.user_id for item in active_assignments} == {reviewer_a.id, reviewer_b.id}
    assert all(item.status == "pending" for item in active_assignments)
    assert all(item.cancellation_reason is None for item in active_assignments)
    assert all(item.decision is None for item in active_assignments)
    assert all(item.completed_at is None for item in active_assignments)


def test_prepare_review_assignments_reopens_one_canonical_assignment_per_reviewer(
    db_session,
    factory,
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer_a = factory.user(username="reviewer_a")
    reviewer_b = factory.user(username="reviewer_b")
    workflow_config = {
        "version": 2,
        "steps": [
            {
                "id": "peer_review",
                "label": "Peer Review",
                "type": "review",
                "ui_variant": "peer_review",
                "assignee_role": "peer_reviewer",
                "order": 0,
                "transitions": {"pass": "producer_gate"},
                "required_reviewer_count": 2,
            },
            {
                "id": "producer_gate",
                "label": "Producer Gate",
                "type": "approval",
                "assignee_role": "producer",
                "order": 1,
                "transitions": {"approve": "__completed"},
            },
        ],
    }
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter, reviewer_a, reviewer_b],
        workflow_config=workflow_config,
    )
    track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=reviewer_a)
    old_time = datetime.now(timezone.utc) - timedelta(days=2)
    mid_time = datetime.now(timezone.utc) - timedelta(days=1)
    new_time = datetime.now(timezone.utc)
    db_session.add_all([
        StageAssignment(
            track_id=track.id,
            stage_id="peer_review",
            user_id=reviewer_a.id,
            status="completed",
            decision="pass",
            assigned_at=old_time,
            completed_at=old_time,
        ),
        StageAssignment(
            track_id=track.id,
            stage_id="peer_review",
            user_id=reviewer_a.id,
            status="cancelled",
            cancellation_reason="quorum_met",
            assigned_at=mid_time,
        ),
        StageAssignment(
            track_id=track.id,
            stage_id="peer_review",
            user_id=reviewer_b.id,
            status="pending",
            assigned_at=new_time,
        ),
    ])
    db_session.commit()

    execute_reopen(db_session, album, track, producer, "peer_review")
    db_session.commit()

    assignments = db_session.scalars(
        select(StageAssignment)
        .where(
            StageAssignment.track_id == track.id,
            StageAssignment.stage_id == "peer_review",
        )
        .order_by(StageAssignment.user_id.asc(), StageAssignment.assigned_at.asc())
    ).all()
    active_assignments = [
        assignment
        for assignment in assignments
        if assignment.status in ("pending", "completed")
    ]

    assert len(active_assignments) == 2
    assert {assignment.user_id for assignment in active_assignments} == {
        reviewer_a.id,
        reviewer_b.id,
    }
    assert all(assignment.status == "pending" for assignment in active_assignments)
    assert [
        assignment.cancellation_reason
        for assignment in assignments
        if assignment.status == "cancelled"
    ] == [ASSIGNMENT_CANCEL_REASON_SUPERSEDED]


def test_multi_reviewer_assignments_do_not_allow_early_review_finalization(
    db_session,
    factory,
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer_a = factory.user(username="reviewer_a")
    reviewer_b = factory.user(username="reviewer_b")
    workflow_config = {
        "version": 2,
        "steps": [
            {
                "id": "peer_review",
                "label": "Peer Review",
                "type": "review",
                "ui_variant": "peer_review",
                "assignee_role": "peer_reviewer",
                "order": 0,
                "transitions": {"pass": "producer_gate"},
                "assignment_mode": "manual",
                "required_reviewer_count": 2,
            },
            {
                "id": "producer_gate",
                "label": "Producer Gate",
                "type": "approval",
                "ui_variant": "producer_gate",
                "assignee_role": "producer",
                "order": 1,
                "transitions": {"approve": "__completed"},
            },
        ],
    }
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter, reviewer_a, reviewer_b],
        workflow_config=workflow_config,
    )
    track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=reviewer_a)
    new_time = datetime.now(timezone.utc)
    db_session.add_all([
        StageAssignment(
            track_id=track.id,
            stage_id="peer_review",
            user_id=reviewer_a.id,
            status="pending",
            assigned_at=new_time,
        ),
        StageAssignment(
            track_id=track.id,
            stage_id="peer_review",
            user_id=reviewer_b.id,
            status="pending",
            assigned_at=new_time,
        ),
    ])
    db_session.commit()

    execute_transition(db_session, album, track, reviewer_a, "pass", BackgroundTasks())
    assert track.status == "peer_review"

    with pytest.raises(HTTPException) as exc_info:
        execute_transition(db_session, album, track, reviewer_a, "pass", BackgroundTasks())
    assert exc_info.value.status_code == 403

    execute_transition(db_session, album, track, reviewer_b, "pass", BackgroundTasks())
    assert track.status == "producer_gate"


def test_assign_peer_reviewer_for_step_honors_assignee_override(
    monkeypatch,
    db_session,
    factory,
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    old_reviewer = factory.user(username="old_reviewer")
    new_reviewer = factory.user(username="new_reviewer")
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter, old_reviewer, new_reviewer],
    )
    track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=old_reviewer)
    existing = StageAssignment(
        track_id=track.id,
        stage_id="peer_review",
        user_id=old_reviewer.id,
        status="pending",
    )
    completed = StageAssignment(
        track_id=track.id,
        stage_id="peer_review",
        user_id=new_reviewer.id,
        status="completed",
    )
    db_session.add_all([existing, completed])
    db_session.commit()

    step = StepDef(
        id="peer_review",
        label="Peer Review",
        type="review",
        ui_variant="peer_review",
        assignee_role="peer_reviewer",
        order=1,
        transitions={"pass": "__completed"},
        assignment_mode="manual",
        required_reviewer_count=1,
        assignee_user_id=new_reviewer.id,
    )
    notifications: list[dict] = []

    def capture_notify(_db, recipients, event_type, title, body, *_args, **kwargs):
        notifications.append({
            "recipients": list(recipients),
            "event_type": event_type,
            "title": title,
            "body": body,
            "kwargs": kwargs,
        })

    monkeypatch.setattr("app.workflow_engine.notify", capture_notify)

    assign_peer_reviewer_for_step(db_session, album, track, step, BackgroundTasks(), actor=producer)
    db_session.commit()
    db_session.refresh(track)

    assignments = db_session.scalars(
        select(StageAssignment)
        .where(
            StageAssignment.track_id == track.id,
            StageAssignment.stage_id == "peer_review",
        )
        .order_by(StageAssignment.user_id.asc())
    ).all()

    assert track.peer_reviewer_id == new_reviewer.id
    assert [(item.user_id, item.status, item.cancellation_reason) for item in assignments] == [
        (old_reviewer.id, "cancelled", ASSIGNMENT_CANCEL_REASON_REASSIGNED),
        (new_reviewer.id, "cancelled", ASSIGNMENT_CANCEL_REASON_REASSIGNED),
        (new_reviewer.id, "pending", None),
    ]
    assert notifications == [{
        "recipients": [new_reviewer.id],
        "event_type": "reviewer_assigned",
        "title": "你被指派为评审人",
        "body": f"你已被指派评审「{track.title}」（同行评审）。",
        "kwargs": {
            "related_track_id": track.id,
            "background_tasks": ANY,
            "album_id": track.album_id,
            "webhook_context": {"actor_id": producer.id, "actor_name": producer.display_name},
        },
    }]


def test_notify_assigned_reviewers_reopened_includes_actor_context(monkeypatch, factory, db_session):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=reviewer)
    step = StepDef(
        id="peer_review",
        label="Peer Review",
        type="review",
        ui_variant="peer_review",
        assignee_role="peer_reviewer",
        order=1,
        transitions={"pass": "__completed"},
    )
    notifications: list[dict] = []

    def capture_notify(_db, recipients, event_type, title, body, *_args, **kwargs):
        notifications.append({
            "recipients": list(recipients),
            "event_type": event_type,
            "title": title,
            "body": body,
            "kwargs": kwargs,
        })

    monkeypatch.setattr("app.workflow_engine.notify", capture_notify)

    _notify_assigned_reviewers(
        db_session,
        track,
        step,
        [reviewer.id],
        BackgroundTasks(),
        reopened=True,
        actor=producer,
    )

    assert notifications == [{
        "recipients": [reviewer.id],
        "event_type": "reviewer_assigned",
        "title": "评审已重新开启",
        "body": f"「{track.title}」已重新进入「同行评审」阶段，请继续评审。",
        "kwargs": {
            "related_track_id": track.id,
            "background_tasks": ANY,
            "album_id": track.album_id,
            "webhook_context": {"actor_id": producer.id, "actor_name": producer.display_name},
        },
    }]


def test_review_transition_preserves_pending_discussion_issues(monkeypatch, db_session, factory):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer = factory.user(username="reviewer")
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter, reviewer],
    )
    track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=reviewer)
    issue = factory.issue(
        track=track,
        author=reviewer,
        phase=IssuePhase.PEER,
        status=IssueStatus.PENDING_DISCUSSION,
        source_version_id=track.source_versions[-1].id,
    )
    db_session.add(StageAssignment(
        track_id=track.id,
        stage_id="peer_review",
        user_id=reviewer.id,
        status="pending",
    ))
    db_session.commit()
    notifications: list[dict] = []

    def capture_notify(_db, recipients, event_type, title, body, *_args, **kwargs):
        notifications.append({
            "recipients": list(recipients),
            "event_type": event_type,
            "title": title,
            "body": body,
            "kwargs": kwargs,
        })

    monkeypatch.setattr("app.workflow_engine.notify", capture_notify)

    execute_transition(db_session, album, track, reviewer, "needs_revision", BackgroundTasks())

    assert track.status == "peer_revision"
    assert issue.status == IssueStatus.PENDING_DISCUSSION
    assert all(notification["event_type"] != "issue_status_changed" for notification in notifications)


def test_execute_transition_review_quorum_notification_includes_actor_context(monkeypatch, db_session, factory):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer_a = factory.user(username="reviewer_a")
    reviewer_b = factory.user(username="reviewer_b")
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter, reviewer_a, reviewer_b],
        workflow_config={
            "version": 2,
            "steps": [
                {
                    "id": "custom_review",
                    "label": "Custom Review",
                    "type": "review",
                    "ui_variant": "generic",
                    "assignee_role": "peer_reviewer",
                    "order": 0,
                    "required_reviewer_count": 2,
                    "transitions": {"pass": "producer_gate"},
                },
                {
                    "id": "producer_gate",
                    "label": "Producer Gate",
                    "type": "approval",
                    "assignee_role": "producer",
                    "order": 1,
                    "transitions": {"approve": "__completed"},
                },
            ],
        },
    )
    track = factory.track(album=album, submitter=submitter, status="custom_review", peer_reviewer=None)
    db_session.add_all([
        StageAssignment(track_id=track.id, stage_id="custom_review", user_id=reviewer_a.id, status="completed"),
        StageAssignment(track_id=track.id, stage_id="custom_review", user_id=reviewer_b.id, status="pending"),
    ])
    db_session.commit()

    notifications: list[dict] = []

    def capture_notify(_db, recipients, event_type, title, body, *_args, **kwargs):
        notifications.append({
            "recipients": list(recipients),
            "event_type": event_type,
            "title": title,
            "body": body,
            "kwargs": kwargs,
        })

    monkeypatch.setattr("app.workflow_engine.notify", capture_notify)

    execute_transition(db_session, album, track, reviewer_b, "pass", BackgroundTasks())

    assert track.status == "producer_gate"
    assert any(
        producer.id in n["recipients"]
        and (n["kwargs"].get("webhook_context") or {}).get("actor_id") == reviewer_b.id
        and (n["kwargs"].get("webhook_context") or {}).get("actor_name") == reviewer_b.display_name
        for n in notifications
    )


def test_execute_delivery_upload_respects_confirmation_requirement(factory):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter])
    track = factory.track(album=album, submitter=submitter, status="mastering")

    assert execute_delivery_upload(album, track) is None
    assert execute_delivery_confirm(album, track) == "final_review"


def test_execute_delivery_upload_raises_when_deliver_transition_is_missing(factory):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter],
        workflow_config={
            "version": 2,
            "steps": [
                {
                    "id": "custom_delivery",
                    "label": "Custom Delivery",
                    "type": "delivery",
                    "assignee_role": "mastering_engineer",
                    "order": 0,
                    "transitions": {},
                }
            ],
        },
    )
    track = factory.track(album=album, submitter=submitter, status="custom_delivery")

    with pytest.raises(HTTPException) as excinfo:
        execute_delivery_upload(album, track)

    assert excinfo.value.status_code == 500
    assert "has no 'deliver' transition" in excinfo.value.detail


def test_migrate_tracks_on_workflow_change_reassigns_review_override(db_session, factory):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer = factory.user(username="reviewer")
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter, reviewer],
    )
    old_config = {
        "version": 2,
        "steps": [
            {
                "id": "intake",
                "label": "Intake",
                "type": "approval",
                "assignee_role": "producer",
                "order": 0,
                "transitions": {"accept": "obsolete_review"},
            },
            {
                "id": "obsolete_review",
                "label": "Obsolete Review",
                "type": "review",
                "assignee_role": "peer_reviewer",
                "order": 1,
                "transitions": {"pass": "obsolete_revision"},
            },
            {
                "id": "obsolete_revision",
                "label": "Obsolete Revision",
                "type": "revision",
                "assignee_role": "submitter",
                "order": 2,
                "transitions": {},
            },
        ],
    }
    new_config = {
        "version": 2,
        "steps": [
            {
                "id": "intake",
                "label": "Intake",
                "type": "approval",
                "assignee_role": "producer",
                "order": 0,
                "transitions": {"accept": "producer_gate"},
            },
            {
                "id": "producer_gate",
                "label": "Producer Gate",
                "type": "approval",
                "assignee_role": "producer",
                "order": 1,
                "transitions": {"approve": "__completed"},
            },
            {
                "id": "custom_review",
                "label": "Custom Review",
                "type": "review",
                "assignee_role": "peer_reviewer",
                "order": 2,
                "transitions": {"pass": "__completed"},
                "assignee_user_id": reviewer.id,
            },
        ],
    }

    migrated_track = factory.track(album=album, submitter=submitter, status="obsolete_revision", peer_reviewer=None)
    assigned_track = factory.track(album=album, submitter=submitter, status="custom_review", peer_reviewer=None)

    migrations = migrate_tracks_on_workflow_change(
        db_session,
        album,
        old_config,
        new_config,
        background_tasks=None,
    )
    db_session.commit()
    db_session.refresh(migrated_track)
    db_session.refresh(assigned_track)

    assignment = db_session.scalar(
        select(StageAssignment).where(
            StageAssignment.track_id == assigned_track.id,
            StageAssignment.stage_id == "custom_review",
            StageAssignment.status == "pending",
        )
    )

    assert migrations == [
        {
            "track_id": migrated_track.id,
            "track_title": migrated_track.title,
            "from_step": "obsolete_revision",
            "to_step": "producer_gate",
        }
    ]
    assert migrated_track.status == "producer_gate"
    assert assigned_track.peer_reviewer_id == reviewer.id
    assert assignment is not None
    assert assignment.user_id == reviewer.id


def test_execute_reopen_to_final_review_keeps_cycle_and_only_clears_approvals(
    db_session,
    factory,
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer = factory.user(username="reviewer")
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter, reviewer],
        workflow_config=copy.deepcopy(DEFAULT_WORKFLOW_CONFIG),
    )
    track = factory.track(
        album=album,
        submitter=submitter,
        status="completed",
        peer_reviewer=reviewer,
        version=3,
        workflow_cycle=2,
    )
    delivery = factory.master_delivery(
        track=track,
        uploaded_by=mastering,
        delivery_number=2,
        workflow_cycle=2,
    )
    delivery.producer_approved_at = datetime.now(timezone.utc)
    delivery.submitter_approved_at = datetime.now(timezone.utc)
    db_session.commit()

    preview = compute_reopen_resets(db_session, album, track, "final_review")
    resets = execute_reopen(db_session, album, track, producer, "final_review")
    db_session.commit()
    db_session.refresh(track)
    db_session.refresh(delivery)

    assert preview == ["master_delivery_approvals"]
    assert resets == ["master_delivery_approvals"]
    assert track.status == "final_review"
    assert track.workflow_cycle == 2
    assert delivery.producer_approved_at is None
    assert delivery.submitter_approved_at is None
    assert db_session.get(MasterDelivery, delivery.id) is not None


def test_can_act_allows_delivery_deliver_for_step_actor(factory):
    """can_act permits the delivery step actor to issue the ``deliver`` action
    even though it is excluded from the action-bar allowlist (the router raises
    a 409 pointing at the upload flow)."""
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter])
    track = factory.track(album=album, submitter=submitter, status="mastering")
    config = parse_workflow_config(album)

    assert can_act(config, track, mastering, album, "deliver", db=factory.session) is True
    assert can_act(config, track, submitter, album, "deliver", db=factory.session) is False
    # Non-delivery decisions are unaffected.
    assert can_act(config, track, submitter, album, "request_revision", db=factory.session) is False


def test_notify_transition_to_review_step_notifies_all_assigned_reviewers(monkeypatch, db_session, factory):
    """_notify_transition must notify every reviewer assigned to a review
    target stage, not just the legacy single peer_reviewer_id column."""
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer_a = factory.user(username="reviewer_a")
    reviewer_b = factory.user(username="reviewer_b")
    workflow_config = {
        "version": 2,
        "steps": [
            {
                "id": "intake",
                "label": "Intake",
                "type": "approval",
                "ui_variant": "intake",
                "assignee_role": "producer",
                "order": 0,
                "transitions": {"accept": "custom_review"},
            },
            {
                "id": "custom_review",
                "label": "Custom Review",
                "type": "review",
                "ui_variant": "generic",
                "assignee_role": "peer_reviewer",
                "order": 1,
                "transitions": {"pass": "__completed"},
                "assignment_mode": "fixed",
                "reviewer_pool": [reviewer_a.id, reviewer_b.id],
                "required_reviewer_count": 2,
            },
        ],
    }
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter, reviewer_a, reviewer_b],
        workflow_config=workflow_config,
    )
    track = factory.track(album=album, submitter=submitter, status="intake")

    notifications: list[dict] = []

    def capture_notify(_db, recipients, event_type, title, body, *_args, **kwargs):
        notifications.append({"recipients": list(recipients), "event_type": event_type})

    monkeypatch.setattr("app.workflow_engine.notify", capture_notify)

    execute_transition(db_session, album, track, producer, "accept", BackgroundTasks())
    db_session.commit()

    assert track.status == "custom_review"
    status_notifications = [
        notification for notification in notifications
        if notification["event_type"] == "track_status_changed"
    ]
    assert status_notifications, "expected a track_status_changed notification"
    recipients: set[int] = set()
    for notification in status_notifications:
        recipients.update(notification["recipients"])
    assert reviewer_a.id in recipients
    assert reviewer_b.id in recipients


# ── P1 #5: Auto-settled peer review stalls, deadlocks & aggregation ──────────


@pytest.mark.parametrize(
    ("first_vote", "second_vote"),
    [
        ("pass", "needs_revision"),
        ("needs_revision", "pass"),
        ("needs_revision", "needs_revision"),
    ],
)
def test_first_revision_request_settles_symmetrically_at_quorum(
    db_session,
    factory,
    first_vote,
    second_vote,
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer_a = factory.user(username="reviewer_a")
    reviewer_b = factory.user(username="reviewer_b")
    workflow_config = {
        "version": 2,
        "steps": [
            {
                "id": "peer_review",
                "label": "Peer Review",
                "type": "review",
                "ui_variant": "peer_review",
                "assignee_role": "peer_reviewer",
                "order": 0,
                "transitions": {"pass": "producer_gate", "needs_revision": "peer_revision"},
                "assignment_mode": "manual",
                "required_reviewer_count": 2,
                "revision_step": "peer_revision",
                "revision_decision_policy": "first_revision_request",
            },
            {
                "id": "peer_revision",
                "label": "Peer Revision",
                "type": "revision",
                "assignee_role": "submitter",
                "order": 1,
                "return_to": "peer_review",
                "transitions": {},
            },
            {
                "id": "producer_gate",
                "label": "Producer Gate",
                "type": "approval",
                "ui_variant": "producer_gate",
                "assignee_role": "producer",
                "order": 2,
                "transitions": {"approve": "__completed"},
            },
        ],
    }
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter, reviewer_a, reviewer_b],
        workflow_config=workflow_config,
    )
    track = factory.track(album=album, submitter=submitter, status="peer_review")
    db_session.add_all([
        StageAssignment(track_id=track.id, stage_id="peer_review", user_id=reviewer_a.id, status="pending"),
        StageAssignment(track_id=track.id, stage_id="peer_review", user_id=reviewer_b.id, status="pending"),
    ])
    db_session.commit()

    execute_transition(db_session, album, track, reviewer_a, first_vote, BackgroundTasks())
    assert track.status == "peer_review"

    execute_transition(db_session, album, track, reviewer_b, second_vote, BackgroundTasks())
    assert track.status == "peer_revision"


def test_lowering_required_reviewer_count_settles_quorum_and_preserves_revision_vote(
    db_session,
    factory,
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer_a = factory.user(username="reviewer_a")
    reviewer_b = factory.user(username="reviewer_b")

    old_config = {
        "version": 2,
        "steps": [
            {
                "id": "peer_review",
                "label": "Peer Review",
                "type": "review",
                "ui_variant": "peer_review",
                "assignee_role": "peer_reviewer",
                "order": 0,
                "transitions": {"pass": "producer_gate", "needs_revision": "peer_revision"},
                "assignment_mode": "auto",
                "reviewer_pool": [reviewer_a.id, reviewer_b.id],
                "required_reviewer_count": 2,
                "revision_step": "peer_revision",
            },
            {
                "id": "peer_revision",
                "label": "Peer Revision",
                "type": "revision",
                "assignee_role": "submitter",
                "order": 1,
                "return_to": "peer_review",
                "transitions": {},
            },
            {
                "id": "producer_gate",
                "label": "Producer Gate",
                "type": "approval",
                "ui_variant": "producer_gate",
                "assignee_role": "producer",
                "order": 2,
                "transitions": {"approve": "__completed"},
            },
        ],
    }
    new_config = copy.deepcopy(old_config)
    new_config["steps"][0]["required_reviewer_count"] = 1

    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter, reviewer_a, reviewer_b],
        workflow_config=old_config,
    )
    now = datetime.now(timezone.utc)

    # Track 1: R1 already voted needs_revision, R2 still pending -> lowering required count to 1 settles it.
    track_migrate = factory.track(album=album, submitter=submitter, status="peer_review")
    a1 = StageAssignment(
        track_id=track_migrate.id,
        stage_id="peer_review",
        user_id=reviewer_a.id,
        status="completed",
        decision="needs_revision",
        assigned_at=now,
        completed_at=now,
    )
    a2 = StageAssignment(
        track_id=track_migrate.id,
        stage_id="peer_review",
        user_id=reviewer_b.id,
        status="pending",
        assigned_at=now,
    )
    db_session.add_all([a1, a2])
    db_session.commit()

    album.workflow_config = json.dumps(new_config)
    migrate_tracks_on_workflow_change(db_session, album, old_config, new_config, background_tasks=None)
    db_session.commit()
    db_session.refresh(track_migrate)
    db_session.refresh(a1)
    db_session.refresh(a2)

    assert track_migrate.status == "peer_revision"
    assert a1.status == "completed"
    assert a2.status == "cancelled"
    assert a2.cancellation_reason == ASSIGNMENT_CANCEL_REASON_QUORUM_MET

    # Track 2: Even if execute_transition runs directly when required_reviewer_count==1 with an
    # earlier needs_revision vote present, the second reviewer's "pass" must NOT drop needs_revision.
    track_direct = factory.track(album=album, submitter=submitter, status="peer_review")
    db_session.add_all([
        StageAssignment(
            track_id=track_direct.id,
            stage_id="peer_review",
            user_id=reviewer_a.id,
            status="completed",
            decision="needs_revision",
            assigned_at=now,
            completed_at=now,
        ),
        StageAssignment(
            track_id=track_direct.id,
            stage_id="peer_review",
            user_id=reviewer_b.id,
            status="pending",
            assigned_at=now,
        ),
    ])
    db_session.commit()

    execute_transition(db_session, album, track_direct, reviewer_b, "pass", BackgroundTasks())
    assert track_direct.status == "peer_revision"


@pytest.mark.parametrize(
    ("first_vote", "second_vote"),
    [
        ("reject", "pass"),
        ("pass", "reject"),
        ("reject", "needs_revision"),
        ("needs_revision", "reject"),
    ],
)
def test_custom_multi_outcome_review_step_deterministically_prioritizes_reject(
    db_session,
    factory,
    first_vote,
    second_vote,
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer_a = factory.user(username="reviewer_a")
    reviewer_b = factory.user(username="reviewer_b")
    workflow_config = {
        "version": 2,
        "steps": [
            {
                "id": "custom_review",
                "label": "Custom Review",
                "type": "review",
                "ui_variant": "generic",
                "assignee_role": "peer_reviewer",
                "order": 0,
                "transitions": {
                    "pass": "producer_gate",
                    "needs_revision": "custom_revision",
                    "reject": "__rejected",
                },
                "assignment_mode": "manual",
                "required_reviewer_count": 2,
                "revision_step": "custom_revision",
            },
            {
                "id": "custom_revision",
                "label": "Custom Revision",
                "type": "revision",
                "assignee_role": "submitter",
                "order": 1,
                "return_to": "custom_review",
                "transitions": {},
            },
            {
                "id": "producer_gate",
                "label": "Producer Gate",
                "type": "approval",
                "assignee_role": "producer",
                "order": 2,
                "transitions": {"approve": "__completed"},
            },
        ],
    }
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter, reviewer_a, reviewer_b],
        workflow_config=workflow_config,
    )
    track = factory.track(album=album, submitter=submitter, status="custom_review")
    db_session.add_all([
        StageAssignment(track_id=track.id, stage_id="custom_review", user_id=reviewer_a.id, status="pending"),
        StageAssignment(track_id=track.id, stage_id="custom_review", user_id=reviewer_b.id, status="pending"),
    ])
    db_session.commit()

    execute_transition(db_session, album, track, reviewer_a, first_vote, BackgroundTasks())
    assert track.status == "custom_review"

    execute_transition(db_session, album, track, reviewer_b, second_vote, BackgroundTasks())
    assert track.status == "rejected"
    assert track.rejection_mode == RejectionMode.FINAL


def test_mastering_multi_reviewer_step_preserves_revision_type_and_falls_back_safely(
    db_session,
    factory,
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer_a = factory.user(username="reviewer_a")
    reviewer_b = factory.user(username="reviewer_b")
    workflow_config = {
        "version": 2,
        "steps": [
            {
                "id": "mastering_review",
                "label": "Mastering Review",
                "type": "review",
                "ui_variant": "mastering",
                "assignee_role": "peer_reviewer",
                "order": 0,
                "transitions": {
                    "pass": "final_review",
                    "request_revision": "mastering_revision",
                },
                "assignment_mode": "manual",
                "required_reviewer_count": 2,
                "revision_step": "mastering_revision",
            },
            {
                "id": "mastering_revision",
                "label": "Mastering Revision",
                "type": "revision",
                "assignee_role": "submitter",
                "order": 1,
                "return_to": "mastering_review",
                "transitions": {},
            },
            {
                "id": "final_review",
                "label": "Final Review",
                "type": "approval",
                "ui_variant": "final_review",
                "assignee_role": "producer",
                "order": 2,
                "transitions": {},
            },
        ],
    }
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter, reviewer_a, reviewer_b],
        workflow_config=workflow_config,
    )

    # Case 1: R1 specifies revision_type="stem_files", R2 votes "pass" without revision_type.
    track_preserved = factory.track(album=album, submitter=submitter, status="mastering_review")
    db_session.add_all([
        StageAssignment(track_id=track_preserved.id, stage_id="mastering_review", user_id=reviewer_a.id, status="pending"),
        StageAssignment(track_id=track_preserved.id, stage_id="mastering_review", user_id=reviewer_b.id, status="pending"),
    ])
    db_session.commit()

    execute_transition(
        db_session, album, track_preserved, reviewer_a, "request_revision",
        BackgroundTasks(), revision_type="stem_files",
    )
    assert track_preserved.status == "mastering_review"
    assert track_preserved.requested_revision_type == "stem_files"

    execute_transition(db_session, album, track_preserved, reviewer_b, "pass", BackgroundTasks())
    assert track_preserved.status == "mastering_revision"
    assert track_preserved.requested_revision_type == "stem_files"

    # Case 2: R1 had no revision_type recorded, R2 votes "pass" -> safe fallback to "source_audio".
    track_fallback = factory.track(album=album, submitter=submitter, status="mastering_review")
    now = datetime.now(timezone.utc)
    db_session.add_all([
        StageAssignment(
            track_id=track_fallback.id,
            stage_id="mastering_review",
            user_id=reviewer_a.id,
            status="completed",
            decision="request_revision",
            assigned_at=now,
            completed_at=now,
        ),
        StageAssignment(
            track_id=track_fallback.id,
            stage_id="mastering_review",
            user_id=reviewer_b.id,
            status="pending",
            assigned_at=now,
        ),
    ])
    db_session.commit()

    execute_transition(db_session, album, track_fallback, reviewer_b, "pass", BackgroundTasks())
    assert track_fallback.status == "mastering_revision"
    assert track_fallback.requested_revision_type == "source_audio"


def test_settle_quorum_reached_review_tracks_settles_only_stuck_quorum_tracks(db_session, factory):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer_a = factory.user(username="reviewer_a")
    reviewer_b = factory.user(username="reviewer_b")
    workflow_config = copy.deepcopy(DEFAULT_WORKFLOW_CONFIG)
    next(s for s in workflow_config["steps"] if s["id"] == "peer_review")["required_reviewer_count"] = 2

    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter, reviewer_a, reviewer_b],
        workflow_config=workflow_config,
    )
    now = datetime.now(timezone.utc)
    stuck_track = factory.track(album=album, submitter=submitter, status="peer_review")
    waiting_track = factory.track(album=album, submitter=submitter, status="peer_review")
    db_session.add_all([
        StageAssignment(
            track_id=stuck_track.id, stage_id="peer_review", user_id=reviewer_a.id,
            status="completed", decision="pass", assigned_at=now, completed_at=now,
        ),
        StageAssignment(
            track_id=stuck_track.id, stage_id="peer_review", user_id=reviewer_b.id,
            status="completed", decision="needs_revision", assigned_at=now, completed_at=now,
        ),
        StageAssignment(
            track_id=waiting_track.id, stage_id="peer_review", user_id=reviewer_a.id,
            status="completed", decision="pass", assigned_at=now, completed_at=now,
        ),
        StageAssignment(
            track_id=waiting_track.id, stage_id="peer_review", user_id=reviewer_b.id,
            status="pending", assigned_at=now,
        ),
    ])
    db_session.commit()

    settled_count = settle_quorum_reached_review_tracks(db_session)
    db_session.commit()
    db_session.refresh(stuck_track)
    db_session.refresh(waiting_track)

    assert settled_count == 1
    assert stuck_track.status == "peer_revision"
    assert waiting_track.status == "peer_review"


def test_revoke_circle_member_settles_review_track_meeting_quorum(db_session, factory):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer_a = factory.user(username="reviewer_a")
    reviewer_b = factory.user(username="reviewer_b")

    circle = Circle(name="Revoke Settle Circle", created_by=producer.id)
    db_session.add(circle)
    db_session.flush()
    db_session.add_all([
        CircleMember(circle_id=circle.id, user_id=producer.id, role="owner"),
        CircleMember(circle_id=circle.id, user_id=submitter.id, role="member"),
        CircleMember(circle_id=circle.id, user_id=reviewer_a.id, role="member"),
        CircleMember(circle_id=circle.id, user_id=reviewer_b.id, role="member"),
    ])
    workflow_config = copy.deepcopy(DEFAULT_WORKFLOW_CONFIG)
    peer_step = next(s for s in workflow_config["steps"] if s["id"] == "peer_review")
    peer_step["assignment_mode"] = "fixed"
    peer_step["reviewer_pool"] = [reviewer_a.id, reviewer_b.id]

    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter, reviewer_a, reviewer_b],
        workflow_config=workflow_config,
    )
    album.circle_id = circle.id
    track = factory.track(album=album, submitter=submitter, status="peer_review")
    now = datetime.now(timezone.utc)
    a1 = StageAssignment(
        track_id=track.id, stage_id="peer_review", user_id=reviewer_a.id,
        status="completed", decision="pass", assigned_at=now, completed_at=now,
    )
    a2 = StageAssignment(
        track_id=track.id, stage_id="peer_review", user_id=reviewer_b.id,
        status="pending", assigned_at=now,
    )
    db_session.add_all([a1, a2])
    db_session.commit()

    revoke_circle_member_resource_access(db_session, circle.id, reviewer_b.id)
    db_session.commit()
    db_session.refresh(track)
    db_session.refresh(a2)

    assert a2.status == "cancelled"
    assert a2.cancellation_reason == ASSIGNMENT_CANCEL_REASON_CIRCLE_MEMBERSHIP_REVOKED
    assert track.status == "producer_gate"


# ── P1 #6: execute_reopen downstream StageAssignment safety ──────────────────


def test_execute_reopen_downstream_dedupes_and_never_resurrects_removed_or_ineligible_reviewers(
    db_session,
    factory,
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    r_reassigned_then_done = factory.user(username="r_reassigned_then_done")
    r_quorum_then_done = factory.user(username="r_quorum_then_done")
    r_flex_removed = factory.user(username="r_flex_removed")
    r_circle_revoked = factory.user(username="r_circle_revoked")
    r_reassigned_only = factory.user(username="r_reassigned_only")
    r_superseded_only = factory.user(username="r_superseded_only")
    r_suspended = factory.user(username="r_suspended")
    r_left_album = factory.user(username="r_left_album")

    r_suspended.suspended_at = datetime.now(timezone.utc)
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[
            submitter,
            r_reassigned_then_done,
            r_quorum_then_done,
            r_flex_removed,
            r_circle_revoked,
            r_reassigned_only,
            r_superseded_only,
            r_suspended,
            # r_left_album intentionally omitted from album members
        ],
        workflow_config=copy.deepcopy(DEFAULT_WORKFLOW_CONFIG),
    )
    track = factory.track(
        album=album,
        submitter=submitter,
        status="completed",
        workflow_cycle=1,
    )
    t0 = datetime.now(timezone.utc) - timedelta(hours=3)
    t1 = datetime.now(timezone.utc) - timedelta(hours=2)
    t2 = datetime.now(timezone.utc) - timedelta(hours=1)

    rows = [
        # Duplicate user with reassigned + completed (previously crashed with IntegrityError)
        StageAssignment(
            track_id=track.id, stage_id="peer_review", user_id=r_reassigned_then_done.id,
            status="cancelled", cancellation_reason=ASSIGNMENT_CANCEL_REASON_REASSIGNED, assigned_at=t0,
        ),
        StageAssignment(
            track_id=track.id, stage_id="peer_review", user_id=r_reassigned_then_done.id,
            status="completed", decision="pass", assigned_at=t1, completed_at=t2,
        ),
        # Duplicate user with quorum_met + completed (previously crashed with IntegrityError)
        StageAssignment(
            track_id=track.id, stage_id="peer_review", user_id=r_quorum_then_done.id,
            status="cancelled", cancellation_reason=ASSIGNMENT_CANCEL_REASON_QUORUM_MET, assigned_at=t0,
        ),
        StageAssignment(
            track_id=track.id, stage_id="peer_review", user_id=r_quorum_then_done.id,
            status="completed", decision="pass", assigned_at=t1, completed_at=t2,
        ),
        # Non-reopenable cancelled rows that must NEVER be resurrected
        StageAssignment(
            track_id=track.id, stage_id="peer_review", user_id=r_flex_removed.id,
            status="cancelled", cancellation_reason="flexible_removed", assigned_at=t0,
        ),
        StageAssignment(
            track_id=track.id, stage_id="peer_review", user_id=r_circle_revoked.id,
            status="cancelled", cancellation_reason=ASSIGNMENT_CANCEL_REASON_CIRCLE_MEMBERSHIP_REVOKED, assigned_at=t0,
        ),
        StageAssignment(
            track_id=track.id, stage_id="peer_review", user_id=r_reassigned_only.id,
            status="cancelled", cancellation_reason=ASSIGNMENT_CANCEL_REASON_REASSIGNED, assigned_at=t0,
        ),
        StageAssignment(
            track_id=track.id, stage_id="peer_review", user_id=r_superseded_only.id,
            status="cancelled", cancellation_reason=ASSIGNMENT_CANCEL_REASON_SUPERSEDED, assigned_at=t0,
        ),
        # Ineligible completed reviewers (suspended / removed from album scope) -> must be cancelled
        StageAssignment(
            track_id=track.id, stage_id="peer_review", user_id=r_suspended.id,
            status="completed", decision="pass", assigned_at=t1, completed_at=t2,
        ),
        StageAssignment(
            track_id=track.id, stage_id="peer_review", user_id=r_left_album.id,
            status="completed", decision="pass", assigned_at=t1, completed_at=t2,
        ),
    ]
    db_session.add_all(rows)
    db_session.commit()

    # Reopening to "intake" makes "peer_review" a downstream stage in later_stage_ids.
    execute_reopen(db_session, album, track, producer, "intake")
    db_session.commit()

    all_rows = db_session.scalars(
        select(StageAssignment).where(
            StageAssignment.track_id == track.id,
            StageAssignment.stage_id == "peer_review",
        )
    ).all()
    pending_rows = [r for r in all_rows if r.status == "pending"]
    cancelled_by_user: dict[int, list[str | None]] = {}
    for r in all_rows:
        if r.status == "cancelled":
            cancelled_by_user.setdefault(r.user_id, []).append(r.cancellation_reason)

    assert {r.user_id for r in pending_rows} == {r_reassigned_then_done.id, r_quorum_then_done.id}
    assert len(pending_rows) == 2
    assert all(r.decision is None and r.completed_at is None and r.cancellation_reason is None for r in pending_rows)

    assert cancelled_by_user[r_reassigned_then_done.id] == [ASSIGNMENT_CANCEL_REASON_REASSIGNED]
    assert cancelled_by_user[r_quorum_then_done.id] == [ASSIGNMENT_CANCEL_REASON_QUORUM_MET]
    assert cancelled_by_user[r_flex_removed.id] == ["flexible_removed"]
    assert cancelled_by_user[r_circle_revoked.id] == [ASSIGNMENT_CANCEL_REASON_CIRCLE_MEMBERSHIP_REVOKED]
    assert cancelled_by_user[r_reassigned_only.id] == [ASSIGNMENT_CANCEL_REASON_REASSIGNED]
    assert cancelled_by_user[r_superseded_only.id] == [ASSIGNMENT_CANCEL_REASON_SUPERSEDED]
    assert cancelled_by_user[r_suspended.id] == [ASSIGNMENT_CANCEL_REASON_SUPERSEDED]
    assert cancelled_by_user[r_left_album.id] == [ASSIGNMENT_CANCEL_REASON_SUPERSEDED]
