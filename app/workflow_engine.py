"""Generic workflow engine for custom per-album workflows.

This module handles albums that have a non-NULL ``workflow_config``.
Legacy albums (``workflow_config IS NULL``) continue to use the
hardcoded endpoints in ``routers/tracks.py``.

Version 2 of the config schema introduces:
* ``approval`` step type (replaces ``gate``)
* ``producer_revision`` / ``final_revision`` loop stages
* Per-step config: ``assignment_mode``, ``required_reviewer_count``,
  ``allow_permanent_reject``, ``require_confirmation``, etc.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fastapi import BackgroundTasks, HTTPException, status
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from app.models.album import Album
from app.models.master_delivery import MasterDelivery
from app.models.reopen_request import ReopenRequest, ReopenRequestStatus
from app.models.stage_assignment import StageAssignment, StageAssignmentStatus
from app.models.track import Track, TrackStatus, RejectionMode, WorkflowVariant
from app.models.user import User
from app.circle_permissions import album_manager_user_ids, is_album_manager
from app.notifications import notify
# Assignment status constants live in track_queries (the leaf module at the
# bottom of the import graph); they are re-exported here for existing callers.
from app.services.track_queries import (
    ASSIGNMENT_ACTIVE_STATUSES,
    ASSIGNMENT_CANCEL_REASON_QUORUM_MET,
    ASSIGNMENT_CANCEL_REASON_REASSIGNED,
    ASSIGNMENT_CANCEL_REASON_SUPERSEDED,
    ASSIGNMENT_CANCEL_REASON_REVISION_REQUESTED,
    latest_current_cycle_master_delivery,
    current_source_version,
    is_track_composer_actor,
    log_track_event,
    pending_source_followup_request,
    track_composer_actor_ids_for_notify,
    track_composer_actor_ordered_ids,
    track_composer_ids,
)
from app.workflow_defaults import DEFAULT_WORKFLOW_CONFIG, SPECIAL_TARGETS, STEP_TYPE_ALIASES
from app.workflow_user_scope import album_reviewer_scope_user_ids

logger = logging.getLogger(__name__)

REVIEW_FORWARD_DECISIONS = {"pass", "approve"}
REVIEW_REVISION_POLICY_FIRST_REQUEST = "first_revision_request"
DIRECT_REVISION_REQUEST_DECISION = "request_revision_now"
VALID_MASTERING_REVISION_TYPES = ("source_audio", "stem_files")
DEFAULT_MASTERING_REVISION_TYPE = "source_audio"
REOPENABLE_CANCEL_REASONS = {
    None,
    ASSIGNMENT_CANCEL_REASON_QUORUM_MET,
    ASSIGNMENT_CANCEL_REASON_REVISION_REQUESTED,
}


def dedupe_user_ids(user_ids: list[int]) -> list[int]:
    seen: set[int] = set()
    result: list[int] = []
    for user_id in user_ids:
        if user_id in seen:
            continue
        seen.add(user_id)
        result.append(user_id)
    return result


def _eligible_reviewer_pool(
    db: Session,
    album: Album,
    track: Track,
    user_ids: list[int],
    *,
    exclude_user_ids: set[int] | None = None,
) -> list[int]:
    scoped_user_ids = album_reviewer_scope_user_ids(db, album)
    composer_ids = track_composer_ids(track, db)
    excluded = exclude_user_ids or set()
    return [
        user_id
        for user_id in dedupe_user_ids(user_ids)
        if user_id in scoped_user_ids and user_id not in composer_ids and user_id not in excluded
    ]


def _eligible_active_reviewer_user_ids(
    db: Session,
    album: Album,
    track: Track,
    candidate_user_ids: set[int],
) -> set[int]:
    """Return subset of ``candidate_user_ids`` still in scope and active."""
    if not candidate_user_ids:
        return set()
    scoped_ids = (
        album_reviewer_scope_user_ids(db, album) - track_composer_ids(track, db)
    ) & candidate_user_ids
    if not scoped_ids:
        return set()
    return set(
        db.scalars(
            select(User.id).where(
                User.id.in_(scoped_ids),
                User.deleted_at.is_(None),
                User.suspended_at.is_(None),
            )
        ).all()
    )


def required_reviews_for_assignments(
    step: "StepDef",
    assignments: list["StageAssignment"] | None = None,
) -> int:
    if (step.flexible_review or step.assignment_mode == "fixed") and assignments is not None:
        return max(1, len(assignments))
    return max(1, step.required_reviewer_count or 1)


def review_requires_group_finalization(
    step: "StepDef",
    assignments: list["StageAssignment"] | None = None,
) -> bool:
    # Option A simplified peer review: multi-reviewer steps settle automatically
    # once all required reviewers submit — no second-stage group finalization.
    return False


def _review_revision_target(step: "StepDef", steps: list["StepDef"]) -> str | None:
    if step.type != "review":
        return None
    if step.revision_step:
        return step.revision_step
    for target in step.transitions.values():
        target_step = get_step_by_id(steps, target)
        if target_step and target_step.type == "revision":
            return target
    return None


def _review_revision_decision(step: "StepDef", revision_target: str | None) -> str | None:
    if not revision_target:
        return None
    for decision, target in step.transitions.items():
        if target == revision_target:
            return decision
    return None


def _should_prefer_assignment(candidate: StageAssignment, current: StageAssignment) -> bool:
    if candidate.status == StageAssignmentStatus.PENDING and current.status != StageAssignmentStatus.PENDING:
        return True
    if candidate.status != StageAssignmentStatus.PENDING and current.status == StageAssignmentStatus.PENDING:
        return False
    if candidate.assigned_at != current.assigned_at:
        return candidate.assigned_at > current.assigned_at
    return candidate.id > current.id


def _dedupe_assignments_by_user(assignments: list[StageAssignment]) -> list[StageAssignment]:
    selected: dict[int, StageAssignment] = {}
    user_order: list[int] = []
    for assignment in assignments:
        current = selected.get(assignment.user_id)
        if current is None:
            selected[assignment.user_id] = assignment
            user_order.append(assignment.user_id)
            continue
        if _should_prefer_assignment(assignment, current):
            selected[assignment.user_id] = assignment
    return [selected[user_id] for user_id in user_order]


def _mark_superseded_active_assignments(
    assignments: list[StageAssignment],
    canonical_assignments: list[StageAssignment],
) -> None:
    canonical_ids = {
        assignment.id
        for assignment in canonical_assignments
        if assignment.id is not None
    }
    for assignment in assignments:
        if assignment.id in canonical_ids:
            continue
        if assignment.status in ASSIGNMENT_ACTIVE_STATUSES:
            assignment.status = StageAssignmentStatus.CANCELLED
            assignment.cancellation_reason = ASSIGNMENT_CANCEL_REASON_SUPERSEDED


def review_active_assignments(
    db: Session,
    track_id: int,
    stage_id: str,
) -> list[StageAssignment]:
    assignments = list(
        db.scalars(
            select(StageAssignment)
            .where(
                StageAssignment.track_id == track_id,
                StageAssignment.stage_id == stage_id,
                StageAssignment.status.in_(ASSIGNMENT_ACTIVE_STATUSES),
            )
            .order_by(StageAssignment.assigned_at.asc(), StageAssignment.id.asc())
            .execution_options(populate_existing=True)
        ).all()
    )
    return _dedupe_assignments_by_user(assignments)


def _set_track_peer_reviewer_from_assignments(
    track: Track,
    step: "StepDef",
    assignments: list[StageAssignment],
) -> None:
    if step.assignee_role != "peer_reviewer":
        return
    first_active = next((assignment for assignment in assignments if assignment.status in ASSIGNMENT_ACTIVE_STATUSES), None)
    track.peer_reviewer_id = first_active.user_id if first_active else None


def _notify_manual_assignment_needed(
    db: Session,
    album: Album,
    track: Track,
    step: "StepDef",
    background_tasks: BackgroundTasks | None,
    actor: User | None = None,
) -> None:
    if not background_tasks:
        return
    step_label = _step_label_zh(step)
    notify(
        db,
        list(album_manager_user_ids(db, album)),
        "reviewer_assignment_needed",
        "需要手动指派评审人",
        f"「{track.title}」已进入「{step_label}」阶段，需要制作人手动指派评审人。",
        related_track_id=track.id,
        background_tasks=background_tasks,
        album_id=track.album_id,
        webhook_context={"actor_id": actor.id, "actor_name": actor.display_name} if actor else None,
    )


def _notify_assigned_reviewers(
    db: Session,
    track: Track,
    step: "StepDef",
    reviewer_ids: list[int],
    background_tasks: BackgroundTasks | None,
    *,
    reopened: bool = False,
    actor: User | None = None,
) -> None:
    if not reviewer_ids or not background_tasks:
        return
    step_label = _step_label_zh(step)
    title = "评审已重新开启" if reopened else "你被指派为评审人"
    body = (
        f"「{track.title}」已重新进入「{step_label}」阶段，请继续评审。"
        if reopened
        else f"你已被指派评审「{track.title}」（{step_label}）。"
    )
    notify(
        db,
        reviewer_ids,
        "reviewer_assigned",
        title,
        body,
        related_track_id=track.id,
        background_tasks=background_tasks,
        album_id=track.album_id,
        webhook_context={"actor_id": actor.id, "actor_name": actor.display_name} if actor else None,
    )


def _cancel_review_assignments(
    db: Session,
    track_id: int,
    stage_id: str,
    *,
    reason: str,
    statuses: tuple[str, ...],
) -> None:
    db.execute(
        update(StageAssignment)
        .where(
            StageAssignment.track_id == track_id,
            StageAssignment.stage_id == stage_id,
            StageAssignment.status.in_(statuses),
        )
        .values(status=StageAssignmentStatus.CANCELLED.value, cancellation_reason=reason)
    )


def _cancel_pending_review_assignments(
    db: Session,
    track_id: int,
    stage_id: str,
    *,
    reason: str,
) -> None:
    _cancel_review_assignments(
        db,
        track_id,
        stage_id,
        reason=reason,
        statuses=(StageAssignmentStatus.PENDING.value,),
    )


def cancel_active_review_assignments(
    db: Session,
    track_id: int,
    stage_id: str,
    *,
    reason: str,
) -> None:
    _cancel_review_assignments(
        db,
        track_id,
        stage_id,
        reason=reason,
        statuses=ASSIGNMENT_ACTIVE_STATUSES,
    )


def _clear_current_cycle_master_delivery_approvals(
    db: Session,
    track: Track,
    workflow_cycle: int | None = None,
) -> None:
    db.execute(
        update(MasterDelivery)
        .where(
            MasterDelivery.track_id == track.id,
            MasterDelivery.workflow_cycle == (track.workflow_cycle if workflow_cycle is None else workflow_cycle),
        )
        .values(
            producer_approved_at=None,
            submitter_approved_at=None,
        )
    )


def _discard_internal_review_issues(
    db: Session,
    track: Track,
    background_tasks: "BackgroundTasks | None" = None,
    actor: User | None = None,
) -> None:
    """Retain reviewer-only discussion issues when the workflow advances.

    Pending internal discussions remain explicit so reviewers can publish,
    resolve, or keep discussing them after the track moves to another stage.
    """
    return None


def _is_delivery_transition_user_visible(step: "StepDef", decision: str) -> bool:
    """Return whether a delivery-step transition should appear in the action bar.

    Delivery advancement is driven by delivery upload/confirmation endpoints, so
    the workflow transition API should only expose the non-upload side actions
    (for example, requesting a revision). Older default configs also included a
    mastering -> producer rollback that is no longer a valid path.
    """
    if step.type != "delivery":
        return True
    if decision == "deliver":
        return False
    if (step.ui_variant == "mastering" or step.id == "mastering") and decision == "reject_to_producer_gate":
        return False
    return True


def target_is_mastering_related(step: object) -> bool:
    step_id = getattr(step, "id", "")
    ui_variant = getattr(step, "ui_variant", None)
    return (
        getattr(step, "type", None) == "delivery"
        or ui_variant == "mastering"
        or "master" in step_id
        or "mastering" in step_id
    )

# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass
class StepDef:
    id: str
    label: str
    type: str  # approval | review | revision | delivery
    ui_variant: str | None
    assignee_role: str
    order: int
    transitions: dict[str, str] = field(default_factory=dict)
    return_to: str | None = None
    revision_step: str | None = None
    # Approval-specific
    allow_permanent_reject: bool = False
    # Review-specific
    assignment_mode: str = "manual"  # "manual" | "auto" | "fixed"
    reviewer_pool: list[int] | None = None
    required_reviewer_count: int = 1
    revision_decision_policy: str | None = None
    flexible_review: bool = False
    # Approval/delivery assignee override
    assignee_user_id: int | None = None
    # Delivery-specific
    require_confirmation: bool = False
    # Additional roles that may act on this step (beyond assignee_role)
    actor_roles: list[str] | None = None


@dataclass
class TransitionOption:
    decision: str
    target: str
    label: str


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------


def parse_workflow_config(album: Album) -> dict:
    """Return the parsed workflow config dict for an album.

    Every album is expected to have a non-NULL ``workflow_config`` (the
    album create endpoint always assigns :data:`DEFAULT_WORKFLOW_CONFIG`
    when the caller does not provide one). The built-in default is used as
    a last-resort fallback for any lingering edge case. Handles v1→v2
    migration on the fly (normalises ``gate`` → ``approval``).
    """
    if album.workflow_config:
        config = json.loads(album.workflow_config)
    else:
        config = DEFAULT_WORKFLOW_CONFIG

    # Transparently upgrade v1 configs
    if config.get("version", 1) < 2:
        for step in config.get("steps", []):
            raw_type = step.get("type", "")
            step["type"] = STEP_TYPE_ALIASES.get(raw_type, raw_type)
        config["version"] = 2

    return config


def get_steps(config: dict) -> list[StepDef]:
    """Parse step definitions from a workflow config dict."""
    return [
        StepDef(
            id=s["id"],
            label=s["label"],
            type=STEP_TYPE_ALIASES.get(s["type"], s["type"]),
            ui_variant=s.get("ui_variant"),
            assignee_role=s["assignee_role"],
            order=s["order"],
            transitions=s.get("transitions", {}),
            return_to=s.get("return_to"),
            revision_step=s.get("revision_step"),
            allow_permanent_reject=s.get("allow_permanent_reject", False),
            assignment_mode=s.get("assignment_mode", "manual"),
            reviewer_pool=s.get("reviewer_pool"),
            required_reviewer_count=s.get("required_reviewer_count", 1),
            revision_decision_policy=s.get("revision_decision_policy"),
            assignee_user_id=s.get("assignee_user_id"),
            require_confirmation=s.get("require_confirmation", False),
            actor_roles=s.get("actor_roles"),
        )
        for s in config["steps"]
    ]


def get_step_by_id(steps: list[StepDef], step_id: str) -> StepDef | None:
    for s in steps:
        if s.id == step_id:
            return s
    return None


def infer_issue_phase_for_step(step: StepDef) -> str:
    """Map workflow step metadata to a canonical issue phase.

    Falls back to step id for unknown custom stages so that issue records
    can still be scoped to the active workflow step.
    """
    if step.ui_variant == "peer_review" or step.id == "peer_review":
        return "peer"
    if step.ui_variant == "producer_gate" or step.id == "producer_gate":
        return "producer"
    if step.ui_variant == "mastering" or step.id == "mastering":
        return "mastering"
    if step.ui_variant == "final_review" or step.id == "final_review":
        return "final_review"
    return step.id


def get_current_step(config: dict, track: Track) -> StepDef | None:
    steps = get_steps(config)
    step = get_step_by_id(steps, track.status)
    if step is not None:
        step.flexible_review = step.id in flexible_review_rosters(track)
    return step


def flexible_review_rosters(track: Track) -> dict[str, list[int]]:
    return json.loads(track.flexible_review_stages or "{}")


def lock_review_track(db: Session, track: Track) -> None:
    revision = track.review_revision
    expected_state = (track.status, track.version, track.workflow_cycle)
    result = db.execute(
        update(Track).where(Track.id == track.id, Track.review_revision == revision)
        .values(review_revision=revision + 1),
        execution_options={"synchronize_session": False},
    )
    if result.rowcount != 1:
        raise HTTPException(status_code=409, detail="Review state changed. Refresh and try again.")
    db.refresh(track)
    if (track.status, track.version, track.workflow_cycle) != expected_state:
        raise HTTPException(status_code=409, detail="Track stage changed. Refresh and try again.")


def flexible_review_decisions(config: dict, step: StepDef) -> tuple[str, str | None] | None:
    if step.type != "review" or not (step.ui_variant == "peer_review" or step.id == "peer_review"):
        return None
    steps = get_steps(config)
    forward = [decision for decision, target in step.transitions.items()
               if decision in REVIEW_FORWARD_DECISIONS
               and (target == "__completed" or
                    ((candidate := get_step_by_id(steps, target)) is not None
                     and candidate.order > step.order and candidate.type != "revision"))]
    revision = [decision for decision, target in step.transitions.items()
                if (candidate := get_step_by_id(steps, target)) is not None
                and candidate.type == "revision" and candidate.return_to == step.id
                and not target_is_mastering_related(candidate)]
    if len(forward) != 1 or len(revision) > 1:
        return None
    # Additional custom outcomes cannot be silently collapsed into pass/revise.
    if set(step.transitions) != set(forward + revision):
        return None
    return forward[0], revision[0] if revision else None


def review_state_version(track: Track, album: Album, assignments: list[StageAssignment], *, revision: int | None = None) -> str:
    snapshot = [track.status, track.version, track.workflow_cycle, track.review_revision if revision is None else revision,
                track.flexible_review_stages, album.workflow_config,
                [(a.id, a.user_id, a.status, a.decision) for a in assignments]]
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()


def _is_mastering_revision_target(steps: list["StepDef"], target: str) -> bool:
    if target in SPECIAL_TARGETS:
        return False
    target_step = get_step_by_id(steps, target)
    if target_step is None or target_step.type != "revision" or not target_step.return_to:
        return False
    return_step = get_step_by_id(steps, target_step.return_to)
    return bool(return_step and target_is_mastering_related(return_step))


def _aggregate_review_decisions(
    config: dict,
    track: Track,
    step: "StepDef",
    completed_decisions: list[str],
    *,
    steps: list["StepDef"] | None = None,
) -> tuple[str, str] | None:
    """Deterministically resolve the winning (decision, target) from review votes.

    Precedence (order-independent across all completed decisions):
    1. Terminal rejection (``__rejected`` ahead of ``__rejected_resubmittable``).
    2. Rollback or revision transition (preferring the step's ``revision_decision``).
    3. Neutral transition.
    4. Forward approval.
    """
    valid_decisions = [d for d in completed_decisions if d in step.transitions]
    if not valid_decisions:
        return None

    all_steps = steps if steps is not None else get_steps(config)
    revision_target = _review_revision_target(step, all_steps)
    revision_decision = _review_revision_decision(step, revision_target)
    transition_order = {name: idx for idx, name in enumerate(step.transitions.keys())}

    def _rank(decision_name: str) -> tuple[int, int, int]:
        target = step.transitions[decision_name]
        kind, requires_confirmation = classify_transition(config, track, target)
        order_idx = transition_order.get(decision_name, len(transition_order))
        if kind == "reject" and requires_confirmation:
            return (0, 0 if target == "__rejected" else 1, order_idx)
        if revision_decision is not None and decision_name == revision_decision:
            return (1, 0, order_idx)
        if kind == "revision":
            return (1, 1, order_idx)
        if kind == "reject":
            return (1, 2, order_idx)
        if kind == "neutral":
            return (2, 0, order_idx)
        return (3, 0, order_idx)

    winner = min(set(valid_decisions), key=_rank)
    return winner, step.transitions[winner]


def prepare_flexible_review_entry(db: Session, album: Album, track: Track, step: StepDef,
                                  background_tasks: BackgroundTasks | None, actor: User | None,
                                  *, exclude_user_ids: set[int] | None = None) -> None:
    roster = flexible_review_rosters(track)[step.id]
    eligible = _eligible_reviewer_pool(db, album, track, roster, exclude_user_ids=exclude_user_ids)
    cancel_active_review_assignments(db, track.id, step.id, reason="flexible_new_round")
    db.flush()
    assignments = [StageAssignment(track_id=track.id, stage_id=step.id, user_id=uid,
                                   status="pending", assigned_at=datetime.now(timezone.utc)) for uid in eligible]
    db.add_all(assignments)
    track.review_revision += 1
    _set_track_peer_reviewer_from_assignments(track, step, assignments)
    _notify_assigned_reviewers(db, track, step, eligible, background_tasks, reopened=True, actor=actor)
    if not eligible:
        _notify_manual_assignment_needed(db, album, track, step, background_tasks, actor)
    db.flush()


def get_first_step(config: dict) -> StepDef:
    """Return the first step (lowest order) of the workflow."""
    steps = get_steps(config)
    return min(steps, key=lambda s: s.order)


def get_initial_track_status(album: Album) -> str:
    """Return the initial status for a new track in this album."""
    config = parse_workflow_config(album)
    return get_first_step(config).id


# ---------------------------------------------------------------------------
# Role resolution
# ---------------------------------------------------------------------------


def resolve_assignee(album: Album, track: Track, role_spec: str) -> int | None:
    """Map a role string to a concrete user ID.

    Supported role specs:
    - ``"producer"`` → album.producer_id
    - ``"mastering_engineer"`` → album.mastering_engineer_id
    - ``"peer_reviewer"`` → track.peer_reviewer_id
    - ``"submitter"`` → first composer-side actor (platform composer, otherwise producer proxy)
    - ``"member:<user_id>"`` → the literal user ID
    """
    if role_spec == "producer":
        return album.producer_id
    if role_spec == "mastering_engineer":
        return album.mastering_engineer_id
    if role_spec == "peer_reviewer":
        return track.peer_reviewer_id
    if role_spec == "submitter":
        actor_ids = track_composer_actor_ordered_ids(track, album)
        return actor_ids[0] if actor_ids else None
    if role_spec.startswith("member:"):
        try:
            return int(role_spec.split(":", 1)[1])
        except (ValueError, IndexError):
            return None
    return None


def _user_matches_role_spec(
    user: User,
    album: Album,
    track: Track,
    role_spec: str,
    db: Session | None = None,
) -> bool:
    if role_spec == "submitter" and is_track_composer_actor(track, album, user.id):
        return True
    if role_spec == "producer":
        return is_album_manager(album, user, db) if db is not None else user.id == album.producer_id
    role_id = resolve_assignee(album, track, role_spec)
    return role_id is not None and user.id == role_id


def user_matches_role(user: User, album: Album, track: Track, step: StepDef, db: Session | None = None) -> bool:
    """Check whether a user may act on a step.

    For steps with ``assignee_user_id`` override, use that directly.
    For review steps, check ``StageAssignment`` (handled at call site).
    Otherwise, fall back to role-based matching.
    Also checks ``actor_roles`` for steps that allow multiple roles to act
    (e.g. final_review where both producer and submitter can reject).
    """
    if step.assignee_user_id:
        return user.id == step.assignee_user_id
    if _user_matches_role_spec(user, album, track, step.assignee_role, db):
        return True
    if step.actor_roles:
        for role in step.actor_roles:
            if _user_matches_role_spec(user, album, track, role, db):
                return True
    return False


def user_matches_role_or_assignment(
    user: User, album: Album, track: Track, step: StepDef, db: Session,
    review_assignments: list[StageAssignment] | None = None,
) -> bool:
    """Like user_matches_role but also checks StageAssignment for review steps.

    ``review_assignments`` lets callers that already computed the active
    assignments for this step pass them in to avoid a duplicate query.
    """
    if step.type == "review":
        if review_assignments is None:
            review_assignments = review_active_assignments(db, track.id, step.id)
        has_assignments = bool(review_assignments)
        if has_assignments:
            assignment = db.scalar(
                select(StageAssignment.id).where(
                    StageAssignment.track_id == track.id,
                    StageAssignment.stage_id == step.id,
                    StageAssignment.user_id == user.id,
                    StageAssignment.status.in_(ASSIGNMENT_ACTIVE_STATUSES),
                )
            )
            return assignment is not None
        if step.assignment_mode == "manual":
            return False
    return user_matches_role(user, album, track, step, db)


# ---------------------------------------------------------------------------
# Review assignment
# ---------------------------------------------------------------------------


def assign_reviewers(
    db: Session,
    album: Album,
    track: Track,
    step: StepDef,
    background_tasks: BackgroundTasks | None = None,
    actor: User | None = None,
    *,
    exclude_user_ids: set[int] | None = None,
) -> list[int]:
    """Assign reviewers for a review step.

    Returns list of assigned user IDs.  For ``auto`` mode, uses load-balanced
    selection from the reviewer pool.  For ``fixed`` mode, assigns every
    fixed reviewer except the track submitter.  Falls back to manual (notify
    producer) if no reviewer can be assigned.
    """
    if step.type != "review":
        return []

    count = max(1, step.required_reviewer_count or 1)
    if step.assignment_mode == "fixed":
        selected = _eligible_reviewer_pool(
            db, album, track, step.reviewer_pool or [], exclude_user_ids=exclude_user_ids
        )

        if not selected:
            logger.warning(
                "Fixed reviewer pool empty after excluding submitter for track %d step '%s'. "
                "Falling back to manual.",
                track.id, step.id,
            )
            _notify_manual_assignment_needed(db, album, track, step, background_tasks, actor)
            return []

        now = datetime.now(timezone.utc)
        for uid in selected:
            db.add(StageAssignment(
                track_id=track.id,
                stage_id=step.id,
                user_id=uid,
                status=StageAssignmentStatus.PENDING.value,
                cancellation_reason=None,
                assigned_at=now,
            ))
        _notify_assigned_reviewers(db, track, step, selected, background_tasks, actor=actor)
        return selected

    if step.assignment_mode == "auto":
        candidates = _eligible_reviewer_pool(
            db, album, track, step.reviewer_pool or [], exclude_user_ids=exclude_user_ids
        )

        if len(candidates) < count:
            # Fallback to manual — notify producer
            logger.warning(
                "Auto-assign pool insufficient for track %d step '%s' "
                "(need %d, have %d). Falling back to manual.",
                track.id, step.id, count, len(candidates),
            )
            _notify_manual_assignment_needed(db, album, track, step, background_tasks, actor)
            return []

        # Load-balanced: pick candidates with fewest pending assignments
        pending_counts = dict(
            db.execute(
                select(
                    StageAssignment.user_id,
                    func.count(StageAssignment.id),
                ).where(
                    StageAssignment.user_id.in_(candidates),
                    StageAssignment.status == StageAssignmentStatus.PENDING.value,
                ).group_by(StageAssignment.user_id)
            ).all()
        )
        # Sort by load (ascending), then pick top N
        candidates.sort(key=lambda uid: pending_counts.get(uid, 0))
        selected = candidates[:count]

        now = datetime.now(timezone.utc)
        for uid in selected:
            db.add(StageAssignment(
                track_id=track.id,
                stage_id=step.id,
                user_id=uid,
                status=StageAssignmentStatus.PENDING.value,
                cancellation_reason=None,
                assigned_at=now,
            ))
        _notify_assigned_reviewers(db, track, step, selected, background_tasks, actor=actor)
        return selected

    # Manual mode — no auto-assignment
    return []


def assign_peer_reviewer_for_step(
    db: Session, album: Album, track: Track, step: StepDef,
    background_tasks: BackgroundTasks | None = None,
    actor: User | None = None,
    *,
    exclude_user_ids: set[int] | None = None,
) -> None:
    """Handle reviewer assignment when entering a review step.

    Manual review stages now stay blocked until the producer explicitly assigns
    reviewers. Auto-assignment and explicit assignee overrides continue to
    create StageAssignment records immediately.
    """
    if step.type != "review":
        return

    if step.id in flexible_review_rosters(track):
        prepare_flexible_review_entry(
            db, album, track, step, background_tasks, actor, exclude_user_ids=exclude_user_ids
        )
        return

    cancel_active_review_assignments(
        db,
        track.id,
        step.id,
        reason=ASSIGNMENT_CANCEL_REASON_REASSIGNED,
    )

    # Step-level assignee_user_id override takes precedence over all other modes.
    if step.assignee_user_id:
        selected = _eligible_reviewer_pool(
            db, album, track, [step.assignee_user_id], exclude_user_ids=exclude_user_ids
        )
        if not selected:
            logger.warning(
                "Review assignee override for track %d step '%s' is not eligible. "
                "Falling back to manual.",
                track.id,
                step.id,
            )
            _set_track_peer_reviewer_from_assignments(track, step, [])
            _notify_manual_assignment_needed(db, album, track, step, background_tasks, actor)
            db.flush()
            return
        assignment = StageAssignment(
            track_id=track.id,
            stage_id=step.id,
            user_id=selected[0],
            status=StageAssignmentStatus.PENDING.value,
            cancellation_reason=None,
            assigned_at=datetime.now(timezone.utc),
        )
        db.add(assignment)
        _set_track_peer_reviewer_from_assignments(track, step, [assignment])
        _notify_assigned_reviewers(db, track, step, selected, background_tasks, actor=actor)
        db.flush()
        return

    if step.assignment_mode == "manual":
        _set_track_peer_reviewer_from_assignments(track, step, [])
        _notify_manual_assignment_needed(db, album, track, step, background_tasks, actor)
        return

    assigned = assign_reviewers(
        db, album, track, step, background_tasks, actor, exclude_user_ids=exclude_user_ids
    )
    assignments = [
        StageAssignment(track_id=track.id, stage_id=step.id, user_id=uid, status=StageAssignmentStatus.PENDING.value)
        for uid in assigned
    ]
    _set_track_peer_reviewer_from_assignments(track, step, assignments)
    db.flush()


def prepare_review_assignments_for_stage_entry(
    db: Session,
    album: Album,
    track: Track,
    stage_id: str,
    background_tasks: BackgroundTasks | None = None,
    actor: User | None = None,
) -> None:
    """Ensure assignments are ready when a track enters a review stage.

    When a review step is revisited (for example after a revision upload),
    preserve the original reviewer set by reopening previous assignments.
    If there is no assignment history yet, fall back to normal assignment.
    """
    config = parse_workflow_config(album)
    step = get_step_by_id(get_steps(config), stage_id)
    if step is None or step.type != "review":
        return

    if step.id in flexible_review_rosters(track):
        prepare_flexible_review_entry(db, album, track, step, background_tasks, actor)
        return

    existing_assignments = db.scalars(
        select(StageAssignment).where(
            StageAssignment.track_id == track.id,
            StageAssignment.stage_id == step.id,
        )
    ).all()

    if not existing_assignments:
        assign_peer_reviewer_for_step(db, album, track, step, background_tasks, actor)
        return

    eligible_user_ids = _eligible_active_reviewer_user_ids(
        db, album, track, {assignment.user_id for assignment in existing_assignments}
    )
    reopenable_assignments = [
        assignment
        for assignment in existing_assignments
        if assignment.user_id in eligible_user_ids
        and (
            assignment.status in ASSIGNMENT_ACTIVE_STATUSES
            or (
                assignment.status == StageAssignmentStatus.CANCELLED
                and assignment.cancellation_reason in REOPENABLE_CANCEL_REASONS
            )
        )
    ]
    canonical_assignments = _dedupe_assignments_by_user(reopenable_assignments)
    _mark_superseded_active_assignments(existing_assignments, canonical_assignments)
    db.flush()

    reopened_user_ids: list[int] = []
    for assignment in canonical_assignments:
        if assignment.status in {StageAssignmentStatus.COMPLETED, StageAssignmentStatus.CANCELLED}:
            assignment.status = StageAssignmentStatus.PENDING
            assignment.completed_at = None
            assignment.decision = None
            assignment.cancellation_reason = None
            reopened_user_ids.append(assignment.user_id)

    active_assignments = [assignment for assignment in existing_assignments if assignment.status in ASSIGNMENT_ACTIVE_STATUSES]
    if not active_assignments:
        assign_peer_reviewer_for_step(db, album, track, step, background_tasks, actor)
        return
    _set_track_peer_reviewer_from_assignments(track, step, active_assignments)
    _notify_assigned_reviewers(db, track, step, reopened_user_ids, background_tasks, reopened=True, actor=actor)


# ---------------------------------------------------------------------------
# Allowed transitions
# ---------------------------------------------------------------------------


def classify_transition(config: dict, track: Track, target: str) -> tuple[str, bool]:
    """Classify a transition target into (kind, requires_confirmation).

    Kind is derived from the target step semantics rather than the decision
    name: terminal ``__rejected*`` targets and backwards transitions are
    ``reject``, revision steps are ``revision``, forward/terminal-complete
    targets are ``approve`` and anything else is ``neutral``.
    ``requires_confirmation`` is only set for rejections to a terminal
    ``__rejected*`` target.
    """
    if target == "__completed":
        return "approve", False
    if target.startswith("__rejected"):
        return "reject", True

    steps = get_steps(config)
    target_step = get_step_by_id(steps, target)
    if target_step is None:
        return "neutral", False
    if target_step.type == "revision":
        return "revision", False

    current_step = get_current_step(config, track)
    if current_step is not None:
        if target_step.order < current_step.order:
            return "reject", False
        if target_step.order > current_step.order:
            return "approve", False
    return "neutral", False


def get_allowed_transitions(
    config: dict, track: Track, user: User, album: Album,
    db: Session | None = None,
    review_assignments: list[StageAssignment] | None = None,
) -> list[TransitionOption]:
    """Return the transitions the current user may take on this track.

    ``review_assignments`` lets callers that already computed the active
    assignments for the current review step pass them in to avoid duplicate
    queries; when omitted they are queried here (requires ``db``).
    """
    step = get_current_step(config, track)
    if step is None:
        return []

    steps = get_steps(config)
    configured_transitions_allowed = True
    can_request_direct_revision = False
    revision_target: str | None = None

    # Review steps use assignment state rather than the legacy role fallback.
    if step.type == "review":
        if review_assignments is None:
            if db is None:
                return []
            review_assignments = review_active_assignments(db, track.id, step.id)
        if not review_assignments:
            return []
        user_pending_assignment = next(
            (assignment for assignment in review_assignments if assignment.user_id == user.id and assignment.status == StageAssignmentStatus.PENDING),
            None,
        )
        user_completed_assignment = next(
            (assignment for assignment in review_assignments if assignment.user_id == user.id and assignment.status == StageAssignmentStatus.COMPLETED),
            None,
        )
        completed_reviews = sum(1 for assignment in review_assignments if assignment.status == StageAssignmentStatus.COMPLETED)
        required_reviews = required_reviews_for_assignments(step, review_assignments)
        quorum_reached = completed_reviews >= required_reviews
        can_finalize_group_review = (
            user_completed_assignment is not None
            and review_requires_group_finalization(step, review_assignments)
            and quorum_reached
        )
        configured_transitions_allowed = user_pending_assignment is not None or can_finalize_group_review
        revision_target = _review_revision_target(step, steps)
        revision_decision = _review_revision_decision(step, revision_target)
        can_request_direct_revision = (
            not step.flexible_review
            and step.revision_decision_policy == REVIEW_REVISION_POLICY_FIRST_REQUEST
            and revision_target is not None
            and revision_decision is not None
            and (
                user_pending_assignment is not None
                or user_completed_assignment is not None
                and user_completed_assignment.decision == revision_decision
            )
        )
        if user_pending_assignment is None and not (
            can_finalize_group_review
        ) and not can_request_direct_revision:
            return []
    elif not user_matches_role(user, album, track, step, db):
        return []

    is_final_review = step.ui_variant == "final_review" or step.id == "final_review"
    is_final_review_manager = (
        is_album_manager(album, user, db) if db is not None else user.id == album.producer_id
    )

    options: list[TransitionOption] = []
    if configured_transitions_allowed:
        for decision, target in step.transitions.items():
            # Final-review direct rollbacks (e.g. reject_to_mastering) are producer-only;
            # non-producer composers use the dedicated ``request_return`` notification flow.
            if is_final_review and not is_final_review_manager:
                continue
            if step.flexible_review:
                supported = flexible_review_decisions(config, step)
                if supported is None or decision not in supported:
                    continue
            if not _is_delivery_transition_user_visible(step, decision):
                continue
            # Hide transitions whose target step has a lower order than the
            # current step when they are not explicit rollback actions. This
            # guards stale forward transitions after step reordering (e.g.
            # peer_review before intake) while still allowing configured
            # ``reject_to_*`` rollback targets.
            if target not in SPECIAL_TARGETS:
                target_step = get_step_by_id(steps, target)
                if (
                    target_step
                    and target_step.order < step.order
                    and not decision.startswith("reject_to_")
                ):
                    continue
            label = decision.replace("_", " ").title()
            options.append(TransitionOption(decision=decision, target=target, label=label))

    if step.type == "review" and can_request_direct_revision:
        options.append(TransitionOption(
            decision=DIRECT_REVISION_REQUEST_DECISION,
            target=revision_target,
            label="Request Revision Now",
        ))

    return options


def get_allowed_action_names(
    config: dict, track: Track, user: User, album: Album,
    db: Session | None = None,
    review_assignments: list[StageAssignment] | None = None,
) -> list[str]:
    """Return action names for the ``allowed_actions`` field on TrackRead.

    ``review_assignments`` lets callers that already computed the active
    assignments for the current review step pass them in to avoid duplicate
    queries; when omitted they are queried here (requires ``db``).
    """
    transitions = get_allowed_transitions(
        config, track, user, album, db=db, review_assignments=review_assignments,
    )
    actions = [t.decision for t in transitions]

    step = get_current_step(config, track)

    # Review steps without active assignments → producer should assign reviewers
    if step and step.type == "review" and db is not None:
        if review_assignments is None:
            review_assignments = review_active_assignments(db, track.id, step.id)
        if not review_assignments and is_album_manager(album, user, db):
            actions.append("assign_reviewer")

    # For revision steps, add the implicit "upload_revision" action
    if step and step.type == "revision":
        is_submitter = is_track_composer_actor(track, album, user.id, db)
        # For mastering engineer revision steps
        is_me = album.mastering_engineer_id == user.id
        if step.assignee_user_id is not None:
            if step.assignee_user_id == user.id:
                actions.append("upload_revision")
            return actions
        if step.assignee_role == "submitter" and is_submitter:
            actions.append("upload_revision")
        elif step.assignee_role == "mastering_engineer" and is_me:
            actions.append("upload_revision")

    # For delivery steps with unconfirmed delivery, show confirm action
    if step and step.type == "delivery" and step.require_confirmation:
        assignee_matches = (
            user.id == step.assignee_user_id
            if step.assignee_user_id is not None
            else _user_matches_role_spec(user, album, track, step.assignee_role, db)
        )
        if assignee_matches:
            # Check for unconfirmed delivery
            if db:
                unconfirmed = db.scalar(
                    select(MasterDelivery).where(
                        MasterDelivery.track_id == track.id,
                        MasterDelivery.workflow_cycle == track.workflow_cycle,
                        MasterDelivery.confirmed_at.is_(None),
                    ).order_by(MasterDelivery.delivery_number.desc())
                )
                if unconfirmed:
                    actions.append("confirm_delivery")

    # Final review: add approve_final for producer/submitter who haven't approved yet,
    # and request_return for non-producer composers so they can ask the producer to return the master.
    if step and (step.ui_variant == "final_review" or step.id == "final_review") and db is not None:
        delivery = latest_current_cycle_master_delivery(track)
        is_producer = is_album_manager(album, user, db)
        is_submitter = is_track_composer_actor(track, album, user.id, db)
        if delivery:
            if (is_producer and not delivery.producer_approved_at) or (
                is_submitter and not delivery.submitter_approved_at
            ):
                actions.append("approve_final")
        if is_submitter and not is_producer:
            actions.append("request_return")

    # For rejected + resubmittable tracks
    if (
        track.status == TrackStatus.REJECTED
        and track.rejection_mode == RejectionMode.RESUBMITTABLE
        and is_track_composer_actor(track, album, user.id, db)
    ):
        actions.append("resubmit")

    # For completed tracks, expose the reopen affordances enforced by the
    # reopen endpoints in routers/tracks.py.
    if track.status == TrackStatus.COMPLETED and db is not None:
        if user.id == album.mastering_engineer_id or is_album_manager(album, user, db):
            actions.append("direct_reopen")
        elif is_track_composer_actor(track, album, user.id, db):
            actions.append("request_reopen")

    return actions


def _can_request_source_followup(
    db: Session,
    wf_config: dict,
    track: Track,
    user: User,
    album: Album,
) -> bool:
    if not album.quick_followup_enabled:
        return False
    if track.archived_at is not None:
        return False
    if not is_track_composer_actor(track, album, user.id, db):
        return False
    if track.status in {TrackStatus.REJECTED.value, TrackStatus.SOURCE_FOLLOWUP_PENDING.value}:
        return False
    step = get_current_step(wf_config, track)
    if step is not None and step.type == "revision":
        return False
    pending_reopen = db.scalar(
        select(ReopenRequest.id).where(
            ReopenRequest.track_id == track.id,
            ReopenRequest.status == ReopenRequestStatus.PENDING.value,
        )
    )
    if pending_reopen is not None:
        return False
    return pending_source_followup_request(db, track.id) is None


def compute_allowed_actions(
    config: dict,
    track: Track,
    user: User,
    album: Album,
    db: Session | None = None,
    review_assignments: list[StageAssignment] | None = None,
) -> list[str]:
    """Full workflow action set for ``user`` on ``track``.

    Single source of truth behind both the ``allowed_actions`` field on
    TrackRead and the ``can_act`` predicate: engine actions plus the
    source-followup affordances.

    ``review_assignments`` lets callers that already computed the active
    assignments for the current review step pass them in to avoid duplicate
    queries; when omitted they are queried here (requires ``db``).
    """
    actions = get_allowed_action_names(
        config, track, user, album, db=db, review_assignments=review_assignments,
    )
    if db is None:
        return actions

    pending_followup = pending_source_followup_request(db, track.id)
    if track.status == TrackStatus.SOURCE_FOLLOWUP_PENDING.value:
        if pending_followup:
            if is_track_composer_actor(track, album, user.id, db):
                actions.append("cancel_source_followup")
            if user.id == album.mastering_engineer_id or is_album_manager(album, user, db):
                actions.append("decide_source_followup")
        return actions

    if _can_request_source_followup(db, config, track, user, album):
        actions.append("request_source_followup")
    return actions


def can_act(
    config: dict | None,
    track: Track,
    user: User,
    album: Album,
    action: str,
    db: Session | None = None,
) -> bool:
    """Unified predicate: may ``user`` perform workflow ``action`` on ``track``?"""
    wf_config = config if config is not None else parse_workflow_config(album)
    if action in compute_allowed_actions(wf_config, track, user, album, db=db):
        return True
    # Delivery advancement is driven by the dedicated upload/confirm endpoints,
    # so the ``deliver`` decision (and the legacy mastering rollback) are
    # intentionally excluded from the action-bar allowlist. The step actor is
    # still permitted to perform those actions — the router rejects them with a
    # 409 that points at the upload flow. Returning True here keeps the
    # workflow-transition pre-check from masking that more specific error.
    step = get_current_step(wf_config, track)
    if step is None or step.type != "delivery":
        return False
    if action not in step.transitions or _is_delivery_transition_user_visible(step, action):
        return False
    return user_matches_role(user, album, track, step, db)


def require_can_act(
    config: dict | None,
    track: Track,
    user: User,
    album: Album,
    action: str,
    db: Session | None = None,
    *,
    detail: str = "You cannot perform this action on the track in its current state.",
) -> None:
    """Raising variant of ``can_act`` for HTTP paths (403)."""
    if not can_act(config, track, user, album, action, db=db):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


# ---------------------------------------------------------------------------
# Transition execution
# ---------------------------------------------------------------------------


def execute_transition(
    db: Session,
    album: Album,
    track: Track,
    user: User,
    decision: str,
    background_tasks: BackgroundTasks,
    revision_type: str | None = None,
) -> None:
    """Execute a workflow transition on a track with a custom workflow.

    Validates the decision, updates ``track.status``, logs the event,
    and sends notifications.
    """
    lock_review_track(db, track)
    db.refresh(album)
    if track.archived_at is not None or album.archived_at is not None:
        raise HTTPException(status_code=409, detail="Archived tracks cannot be reviewed.")
    config = parse_workflow_config(album)
    step = get_current_step(config, track)

    if step is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Track is in unknown state '{track.status}'.",
        )

    steps = get_steps(config)
    is_direct_revision_request = decision == DIRECT_REVISION_REQUEST_DECISION
    revision_target = _review_revision_target(step, steps)
    revision_decision = _review_revision_decision(step, revision_target)
    review_assignments: list[StageAssignment] = []
    pending_assignment: StageAssignment | None = None
    completed_assignment: StageAssignment | None = None
    required_reviews = max(1, step.required_reviewer_count or 1)
    completed_reviews = 0
    quorum_reached = False
    requires_group_finalization = review_requires_group_finalization(step)

    # Load review assignment state — used by the permission gate below and the
    # completion logic further down.
    if step.type == "review":
        review_assignments = review_active_assignments(db, track.id, step.id)
        if not review_assignments:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This review stage is waiting for reviewer assignment.",
            )
        pending_assignment = next(
            (assignment for assignment in review_assignments if assignment.user_id == user.id and assignment.status == StageAssignmentStatus.PENDING),
            None,
        )
        completed_assignment = next(
            (assignment for assignment in review_assignments if assignment.user_id == user.id and assignment.status == StageAssignmentStatus.COMPLETED),
            None,
        )
        required_reviews = required_reviews_for_assignments(step, review_assignments)
        requires_group_finalization = review_requires_group_finalization(step, review_assignments)
        completed_reviews = sum(1 for assignment in review_assignments if assignment.status == StageAssignmentStatus.COMPLETED)
        quorum_reached = completed_reviews >= required_reviews

    if is_direct_revision_request:
        if step.type != "review":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid decision '{decision}' for step '{step.id}'.",
            )
        if step.revision_decision_policy != REVIEW_REVISION_POLICY_FIRST_REQUEST:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Direct revision requests are not enabled for this review step.",
            )
        if revision_target is None or revision_decision is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This review step has no revision target.",
            )
        if completed_assignment is not None and pending_assignment is None and completed_assignment.decision != revision_decision:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only an existing revision request can be used for direct revision.",
            )
        target = revision_target
    elif decision not in step.transitions:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid decision '{decision}' for step '{step.id}'. "
            f"Valid: {list(step.transitions.keys())}",
        )
    else:
        target = step.transitions[decision]

    if not _is_delivery_transition_user_visible(step, decision):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This delivery action must be completed from the delivery upload flow, not the workflow action bar.",
        )

    # Unified permission gate. Mirrors the allowed_actions predicate so the
    # workflow-transition endpoint and this execution path share one source of
    # truth. Kept after decision-validity and delivery-visibility so their more
    # specific error codes (400/409) take precedence over a generic 403.
    require_can_act(
        config, track, user, album, decision, db=db,
        detail="You are not authorised to act on this step.",
    )

    if step.flexible_review:
        if pending_assignment is None:
            raise HTTPException(status_code=409, detail="You have already completed this review.")
        pending_assignment.status = StageAssignmentStatus.COMPLETED
        pending_assignment.decision = decision
        pending_assignment.completed_at = datetime.now(timezone.utc)
        db.flush()
        log_track_event(db, track, user, "workflow_review_progress", from_status=track.status,
                        to_status=track.status, payload={"step": step.id, "decision": decision,
                        "completed_reviews": completed_reviews + 1, "required_reviews": required_reviews})
        finalize_flexible_review(db, album, track, user, background_tasks)
        return

    previous_status = track.status
    is_revision_suggestion = (
        step.type == "review"
        and step.revision_decision_policy == REVIEW_REVISION_POLICY_FIRST_REQUEST
        and revision_decision is not None
        and decision == revision_decision
    )

    # NOTE: SQLite serialises all writes via a single-writer lock, so concurrent
    # reviewer submissions are safe — each transaction sees a consistent snapshot
    # of `completed_reviews`.  If migrating to PostgreSQL, add SELECT … FOR UPDATE
    # on the StageAssignment rows to prevent the same race under MVCC.
    if step.type == "review" and pending_assignment is not None and not is_direct_revision_request:
        original_decision = decision
        if _is_mastering_revision_target(steps, target) and revision_type in VALID_MASTERING_REVISION_TYPES:
            track.requested_revision_type = revision_type

        pending_assignment.status = StageAssignmentStatus.COMPLETED
        pending_assignment.decision = decision
        pending_assignment.completed_at = datetime.now(timezone.utc)
        db.flush()

        finished_reviews = completed_reviews + 1
        quorum_now_met = finished_reviews >= required_reviews

        if is_revision_suggestion and not quorum_now_met:
            log_track_event(
                db, track, user,
                "workflow_review_progress",
                from_status=previous_status,
                to_status=track.status,
                payload={
                    "step": step.id,
                    "phase": infer_issue_phase_for_step(step),
                    "decision": decision,
                    "completed_reviews": finished_reviews,
                    "required_reviews": required_reviews,
                    "quorum_reached": False,
                },
            )
            return

        if not quorum_now_met:
            log_track_event(
                db, track, user,
                "workflow_review_progress",
                from_status=previous_status,
                to_status=track.status,
                payload={
                    "step": step.id,
                    "phase": infer_issue_phase_for_step(step),
                    "decision": decision,
                    "completed_reviews": finished_reviews,
                    "required_reviews": required_reviews,
                    "quorum_reached": False,
                },
            )
            return

        completed_decisions = [
            a.decision
            for a in review_assignments
            if a.status == StageAssignmentStatus.COMPLETED and a.decision is not None
        ]
        if required_reviews > 1 or len(completed_decisions) > 1:
            log_track_event(
                db, track, user,
                "workflow_review_progress",
                from_status=previous_status,
                to_status=track.status,
                payload={
                    "step": step.id,
                    "phase": infer_issue_phase_for_step(step),
                    "decision": decision,
                    "completed_reviews": finished_reviews,
                    "required_reviews": required_reviews,
                    "quorum_reached": True,
                },
            )
        if len(completed_decisions) > 1:
            aggregated = _aggregate_review_decisions(
                config, track, step, completed_decisions, steps=steps
            )
            if aggregated is not None:
                decision, target = aggregated

        if _is_mastering_revision_target(steps, target) and revision_type not in VALID_MASTERING_REVISION_TYPES:
            if track.requested_revision_type in VALID_MASTERING_REVISION_TYPES:
                revision_type = track.requested_revision_type
            elif len(completed_decisions) > 1 or decision != original_decision:
                revision_type = DEFAULT_MASTERING_REVISION_TYPE

    if is_direct_revision_request and pending_assignment is not None:
        pending_assignment.status = StageAssignmentStatus.COMPLETED
        pending_assignment.decision = revision_decision
        pending_assignment.completed_at = datetime.now(timezone.utc)
        db.flush()

    if (
        is_direct_revision_request
        and _is_mastering_revision_target(steps, target)
        and revision_type not in VALID_MASTERING_REVISION_TYPES
    ):
        revision_type = (
            track.requested_revision_type
            if track.requested_revision_type in VALID_MASTERING_REVISION_TYPES
            else DEFAULT_MASTERING_REVISION_TYPE
        )

    _finish_transition(db, album, track, user, config, step, decision, target, background_tasks, revision_type)


def _finish_transition(db: Session, album: Album, track: Track, user: User | None, config: dict,
                       step: StepDef, decision: str, target: str, background_tasks: BackgroundTasks | None = None,
                       revision_type: str | None = None,
                       *, exclude_user_ids: set[int] | None = None) -> None:
    steps = get_steps(config)
    previous_status = track.status
    is_direct_revision_request = decision == DIRECT_REVISION_REQUEST_DECISION
    if step.type == "review":
        _cancel_pending_review_assignments(
            db,
            track.id,
            step.id,
            reason=(
                ASSIGNMENT_CANCEL_REASON_REVISION_REQUESTED
                if is_direct_revision_request
                else ASSIGNMENT_CANCEL_REASON_QUORUM_MET
            ),
        )
        if not is_direct_revision_request and not step.flexible_review:
            _discard_internal_review_issues(db, track, background_tasks, user)

    # Producer-direct intake: skip peer review, mark variant accordingly
    if decision == "accept_producer_direct":
        track.workflow_variant = WorkflowVariant.PRODUCER_DIRECT.value
        track.peer_reviewer_id = None
        track.rejection_mode = None

    # Handle special targets
    if target == "__completed":
        track.status = TrackStatus.COMPLETED.value
    elif target == "__rejected":
        track.status = TrackStatus.REJECTED.value
        track.rejection_mode = RejectionMode.FINAL
    elif target == "__rejected_resubmittable":
        track.status = TrackStatus.REJECTED.value
        track.rejection_mode = RejectionMode.RESUBMITTABLE
    else:
        target_step = get_step_by_id(steps, target)
        if target_step is None:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Workflow config error: target step '{target}' not found.",
            )
        track.status = target
        if decision.startswith("reject_to_") and should_new_cycle(steps, target_step):
            _clear_current_cycle_master_delivery_approvals(db, track)
        # Backward ``reject_to_*`` transitions should preserve the original
        # reviewer instead of re-running auto-assignment: reopen any
        # StageAssignment records for the target step so the same user(s)
        # can re-review without load-balancing picking a different reviewer.
        # Only fall through to fresh assignment if the target step never had
        # an assignment history (edge case, shouldn't happen in practice).
        if decision.startswith("reject_to_") and target_step.type == "review":
            prepare_review_assignments_for_stage_entry(
                db,
                album,
                track,
                target,
                background_tasks,
                user,
            )
        else:
            # Forward: auto-assign reviewers if entering a review step
            assign_peer_reviewer_for_step(
                db, album, track, target_step, background_tasks, user,
                exclude_user_ids=exclude_user_ids,
            )

        # Handle requested_revision_type for mastering revisions
        if target_step.type == "revision":
            # Check if this is a mastering revision
            is_mastering_revision = _is_mastering_revision_target(steps, target)

            if is_mastering_revision:
                # Mastering revisions REQUIRE a revision type
                if revision_type not in VALID_MASTERING_REVISION_TYPES:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Mastering revision requests must specify revision_type ('source_audio' or 'stem_files').",
                    )
                track.requested_revision_type = revision_type
            else:
                # Non-mastering revisions: no restriction, default to None
                track.requested_revision_type = None
        else:
            # Clear the field when not in a revision step
            track.requested_revision_type = None

    log_track_event(
        db, track, user,
        f"workflow_transition_{decision}",
        from_status=previous_status,
        to_status=track.status,
        payload={"step": step.id, "decision": decision, "target": target},
    )

    _notify_transition(db, album, track, step, target, steps, background_tasks, actor=user)


def try_settle_review_step(
    db: Session,
    album: Album,
    track: Track,
    actor: User | None = None,
    background_tasks: BackgroundTasks | None = None,
    *,
    config: dict | None = None,
    exclude_user_ids: set[int] | None = None,
) -> bool:
    """Settle a review step automatically when active completed reviews meet quorum.

    Does not commit; flushes state changes so callers retain transaction control.
    """
    if track.archived_at is not None or album.archived_at is not None:
        return False

    wf_config = config if config is not None else parse_workflow_config(album)
    step = get_current_step(wf_config, track)
    if step is None or step.type != "review":
        return False

    review_assignments = review_active_assignments(db, track.id, step.id)
    if not review_assignments:
        return False

    completed_assignments = [
        a for a in review_assignments if a.status == StageAssignmentStatus.COMPLETED
    ]
    if not completed_assignments:
        return False

    required_reviews = required_reviews_for_assignments(step, review_assignments)
    if len(completed_assignments) < required_reviews:
        return False

    steps = get_steps(wf_config)
    completed_decisions = [
        a.decision for a in completed_assignments if a.decision is not None
    ]
    aggregated = _aggregate_review_decisions(
        wf_config, track, step, completed_decisions, steps=steps
    )
    if aggregated is None:
        return False

    decision, target = aggregated
    revision_type: str | None = None
    if _is_mastering_revision_target(steps, target):
        revision_type = (
            track.requested_revision_type
            if track.requested_revision_type in VALID_MASTERING_REVISION_TYPES
            else DEFAULT_MASTERING_REVISION_TYPE
        )

    track.review_revision += 1
    _finish_transition(
        db,
        album,
        track,
        actor,
        wf_config,
        step,
        decision,
        target,
        background_tasks,
        revision_type=revision_type,
        exclude_user_ids=exclude_user_ids,
    )
    db.flush()
    return True


def settle_quorum_reached_review_tracks(db: Session) -> int:
    """Settle active non-archived review tracks that already reached quorum.

    Intended for startup backfill of in-flight tracks stuck at quorum.
    Does not commit; callers control the transaction boundary.
    """
    candidate_track_ids = list(
        db.scalars(
            select(Track.id)
            .join(Album, Track.album_id == Album.id)
            .join(
                StageAssignment,
                (StageAssignment.track_id == Track.id)
                & (StageAssignment.stage_id == Track.status),
            )
            .where(
                Track.archived_at.is_(None),
                Album.archived_at.is_(None),
                Track.status.notin_(["completed", "rejected"]),
                StageAssignment.status == StageAssignmentStatus.COMPLETED.value,
            )
            .distinct()
        ).all()
    )
    if not candidate_track_ids:
        return 0

    settled = 0
    albums_by_id: dict[int, Album] = {}
    tracks = list(
        db.scalars(
            select(Track)
            .where(Track.id.in_(candidate_track_ids))
            .order_by(Track.id.asc())
        ).all()
    )
    for track in tracks:
        album = albums_by_id.get(track.album_id)
        if album is None:
            album = db.get(Album, track.album_id)
            if album is None:
                continue
            albums_by_id[track.album_id] = album
        if try_settle_review_step(db, album, track, actor=None, background_tasks=None):
            settled += 1
    return settled


def finalize_flexible_review(db: Session, album: Album, track: Track, user: User,
                             background_tasks: BackgroundTasks) -> bool:
    config = parse_workflow_config(album)
    step = get_current_step(config, track)
    if step is None or not step.flexible_review:
        return False
    decisions = flexible_review_decisions(config, step)
    if decisions is None:
        raise HTTPException(status_code=409, detail="This workflow no longer supports flexible review.")
    assignments = review_active_assignments(db, track.id, step.id)
    if not assignments or any(a.status != "completed" for a in assignments):
        return False
    if any(a.decision not in decisions for a in assignments):
        raise HTTPException(status_code=409, detail="Existing review outcomes are incompatible with flexible review.")
    forward, revision = decisions
    decision = revision if revision and any(a.decision == revision for a in assignments) else forward
    _finish_transition(db, album, track, user, config, step, decision,
                       step.transitions[decision], background_tasks)
    return True


def execute_revision_upload(
    album: Album,
    track: Track,
) -> str:
    """Resolve the next status after a source version upload.

    Returns the target step ID. Does NOT update track.status (caller does that).

    Two valid cases:
    1. Track is in a ``revision`` step → return ``step.return_to``.
    2. Track is in ``rejected`` with ``RESUBMITTABLE`` mode → return the first
       step (caller is responsible for resetting rejection_mode/cycle).
    """
    # Resubmit path: a finally-rejected-but-resubmittable track re-enters the
    # workflow at the first step.
    if (
        track.status == TrackStatus.REJECTED
        and track.rejection_mode == RejectionMode.RESUBMITTABLE
    ):
        config = parse_workflow_config(album)
        return get_first_step(config).id

    config = parse_workflow_config(album)
    step = get_current_step(config, track)

    if step is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Track is in unknown state '{track.status}'.",
        )

    if step.type != "revision":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This track is not waiting for a new source version.",
        )

    if not step.return_to:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Revision step '{step.id}' has no return_to target.",
        )

    return step.return_to


def execute_delivery_upload(
    album: Album,
    track: Track,
) -> str | None:
    """Resolve the next status after a master delivery upload.

    Returns the target step ID, or ``None`` if the delivery step has
    ``require_confirmation=True`` (track stays at current step until confirmed).
    """
    config = parse_workflow_config(album)
    step = get_current_step(config, track)

    if step is None or step.type != "delivery":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Track is not in a delivery step.",
        )

    # If confirmation required, don't advance yet
    if step.require_confirmation:
        return None

    deliver_target = step.transitions.get("deliver")
    if not deliver_target:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Delivery step '{step.id}' has no 'deliver' transition.",
        )

    if deliver_target == "__completed":
        return "completed"
    return deliver_target


def execute_delivery_confirm(
    album: Album,
    track: Track,
) -> str:
    """Resolve the next status after delivery confirmation.

    Called when the mastering engineer confirms their upload.
    Returns the target step ID.
    """
    config = parse_workflow_config(album)
    step = get_current_step(config, track)

    if step is None or step.type != "delivery":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Track is not in a delivery step.",
        )

    deliver_target = step.transitions.get("deliver")
    if not deliver_target:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Delivery step '{step.id}' has no 'deliver' transition.",
        )

    if deliver_target == "__completed":
        return "completed"
    return deliver_target


# ---------------------------------------------------------------------------
# Track migration on workflow change
# ---------------------------------------------------------------------------


def migrate_tracks_on_workflow_change(
    db: Session,
    album: Album,
    old_config: dict,
    new_config: dict,
    background_tasks: BackgroundTasks | None = None,
) -> list[dict[str, Any]]:
    """Migrate active tracks when an album's workflow config changes.

    For each track whose current step no longer exists in the new config,
    rolls it back to the nearest preceding step that still exists.
    Returns a list of migration actions taken (for logging/response).
    """
    old_steps = get_steps(old_config)
    new_steps = get_steps(new_config)
    new_step_ids = {s.id for s in new_steps}

    # Build order map for old config
    old_order_map = {s.id: s.order for s in old_steps}

    # Active tracks: not completed, not rejected, not archived
    tracks = db.scalars(
        select(Track).where(
            Track.album_id == album.id,
            Track.archived_at.is_(None),
            Track.status.notin_(["completed", "rejected"]),
        )
    ).all()

    migrations: list[dict[str, Any]] = []
    migrated_track_ids: set[int] = set()

    for track in tracks:
        if track.status in new_step_ids:
            continue  # Step still exists, no migration needed

        old_order = old_order_map.get(track.status)
        if old_order is None:
            # Status doesn't match any old step either — reset to first step
            target = min(new_steps, key=lambda s: s.order)
        else:
            # Find the highest-order new step that comes before the old position
            candidates = [s for s in new_steps if s.order < old_order]
            if candidates:
                target = max(candidates, key=lambda s: s.order)
            else:
                target = min(new_steps, key=lambda s: s.order)

        previous_status = track.status
        track.status = target.id
        migrated_track_ids.add(track.id)

        log_track_event(
            db, track, None,
            "workflow_migration",
            from_status=previous_status,
            to_status=track.status,
            payload={
                "reason": "workflow_config_changed",
                "removed_step": previous_status,
                "migrated_to": target.id,
            },
        )

        migrations.append({
            "track_id": track.id,
            "track_title": track.title,
            "from_step": previous_status,
            "to_step": target.id,
        })

    # Re-attempt assignment for any track currently in a review step whose
    # effective assignee is inconsistent with the new config.  First settle any
    # review tracks that already satisfy quorum under the updated config (for
    # example, when required_reviewer_count was lowered) so completed reviews
    # are never wiped by reassignment.
    new_steps_by_id = {s.id: s for s in new_steps}
    for track in tracks:
        current_step = new_steps_by_id.get(track.status)
        if current_step is None or current_step.type != "review":
            continue

        if track.id not in migrated_track_ids and try_settle_review_step(
            db,
            album,
            track,
            actor=None,
            background_tasks=background_tasks,
            config=new_config,
        ):
            continue

        if current_step.assignment_mode in {"auto", "fixed"}:
            existing = db.scalar(
                select(func.count(StageAssignment.id)).where(
                    StageAssignment.track_id == track.id,
                    StageAssignment.stage_id == current_step.id,
                    StageAssignment.status == StageAssignmentStatus.PENDING.value,
                )
            )
            needs_reassignment = not existing
        elif current_step.assignee_user_id:
            needs_reassignment = track.peer_reviewer_id != current_step.assignee_user_id
        else:
            needs_reassignment = track.peer_reviewer_id is None

        if needs_reassignment:
            assign_peer_reviewer_for_step(db, album, track, current_step, background_tasks)

    return migrations


# ---------------------------------------------------------------------------
# Reopen
# ---------------------------------------------------------------------------


def should_new_cycle(steps: list[StepDef], target_step: StepDef) -> bool:
    """Return True when reopening to ``target_step`` should increment workflow_cycle.

    Cycle increments only when the target is at or before the first delivery
    step (i.e. the master delivery must be redone).  Reopening to a later
    step (e.g. final_review) keeps the same cycle so the existing delivery
    stays current without a fallback lookup.
    """
    delivery_steps = [s for s in steps if s.type == "delivery"]
    if not delivery_steps:
        return True
    first_delivery_order = min(s.order for s in delivery_steps)
    return target_step.order <= first_delivery_order


def _collect_reopen_resets(
    steps: list[StepDef],
    target_step: StepDef,
    track: Track,
    db: Session,
    *,
    new_cycle: bool = True,
) -> list[str]:
    """Return a list of human-readable descriptions of what will be reset."""
    resets: list[str] = []

    target_order = target_step.order
    later_stages = [s for s in steps if s.order > target_order]

    # Stage assignments that will be reset
    later_stage_ids = [s.id for s in later_stages]
    if later_stage_ids:
        assignment_count = db.scalar(
            select(func.count()).select_from(StageAssignment).where(
                StageAssignment.track_id == track.id,
                StageAssignment.stage_id.in_(later_stage_ids),
                or_(
                    StageAssignment.status == StageAssignmentStatus.COMPLETED.value,
                    (StageAssignment.status == StageAssignmentStatus.CANCELLED.value)
                    & or_(
                        StageAssignment.cancellation_reason.is_(None),
                        StageAssignment.cancellation_reason.in_(
                            (
                                ASSIGNMENT_CANCEL_REASON_QUORUM_MET,
                                ASSIGNMENT_CANCEL_REASON_REVISION_REQUESTED,
                            )
                        ),
                    ),
                ),
            )
        ) or 0
        if assignment_count:
            stage_labels = ", ".join(s.label for s in later_stages if s.type == "review")
            if stage_labels:
                resets.append(f"stage_assignments:{stage_labels}")

    # Master delivery approval timestamps
    approval_count = db.scalar(
        select(func.count()).select_from(MasterDelivery).where(
            MasterDelivery.track_id == track.id,
            MasterDelivery.workflow_cycle == track.workflow_cycle,
            (MasterDelivery.producer_approved_at.isnot(None))
            | (MasterDelivery.submitter_approved_at.isnot(None)),
        )
    ) or 0
    if approval_count:
        resets.append("master_delivery_approvals")

    return resets


def compute_reopen_resets(
    db: Session,
    album: Album,
    track: Track,
    target_stage_id: str,
) -> list[str]:
    """Public helper: preview what will be reset without executing the reopen."""
    config = parse_workflow_config(album)
    steps = get_steps(config)
    target_step = get_step_by_id(steps, target_stage_id)
    if target_step is None:
        return []
    new_cycle = should_new_cycle(steps, target_step)
    return _collect_reopen_resets(steps, target_step, track, db, new_cycle=new_cycle)


def _reopen_downstream_row_key(assignment: StageAssignment) -> tuple[int, datetime, int]:
    """Sort key preferring active pending > newest completed > newest reopenable cancelled."""
    if assignment.status == StageAssignmentStatus.PENDING:
        rank = 2
    elif assignment.status == StageAssignmentStatus.COMPLETED:
        rank = 1
    else:
        rank = 0
    return (rank, assignment.assigned_at, assignment.id)


def _reset_downstream_stage_assignments(
    db: Session,
    album: Album,
    track: Track,
    later_stage_ids: list[str],
) -> None:
    """Safely restore reopenable downstream stage assignments to pending.

    Leaves non-reopenable cancelled rows (``reassigned``, ``flexible_removed``,
    ``circle_membership_revoked``, ``superseded``, ``flexible_new_round``, etc.)
    untouched, keeps at most one active row per ``(stage_id, user_id)`` (flushing
    cancellations before restoring chosen rows so the partial unique index
    ``uq_stage_assignments_active_track_stage_user`` is never violated), and
    cancels active rows for users no longer in the album's active reviewer scope.
    """
    if not later_stage_ids:
        return

    rows = list(
        db.scalars(
            select(StageAssignment)
            .where(
                StageAssignment.track_id == track.id,
                StageAssignment.stage_id.in_(later_stage_ids),
            )
            .execution_options(populate_existing=True)
        ).all()
    )
    if not rows:
        return

    eligible_user_ids = _eligible_active_reviewer_user_ids(
        db, album, track, {row.user_id for row in rows}
    )

    by_stage_user: dict[tuple[str, int], list[StageAssignment]] = {}
    for row in rows:
        by_stage_user.setdefault((row.stage_id, row.user_id), []).append(row)

    rows_to_restore: list[StageAssignment] = []
    for (_stage_id, user_id), group in by_stage_user.items():
        if user_id not in eligible_user_ids:
            for row in group:
                if row.status in ASSIGNMENT_ACTIVE_STATUSES:
                    row.status = StageAssignmentStatus.CANCELLED.value
                    row.cancellation_reason = ASSIGNMENT_CANCEL_REASON_SUPERSEDED
            continue

        reopenable = [
            row
            for row in group
            if row.status in ASSIGNMENT_ACTIVE_STATUSES
            or (
                row.status == StageAssignmentStatus.CANCELLED
                and row.cancellation_reason in REOPENABLE_CANCEL_REASONS
            )
        ]
        if not reopenable:
            continue

        chosen = max(reopenable, key=_reopen_downstream_row_key)
        for row in group:
            if row.id != chosen.id and row.status in ASSIGNMENT_ACTIVE_STATUSES:
                row.status = StageAssignmentStatus.CANCELLED.value
                row.cancellation_reason = ASSIGNMENT_CANCEL_REASON_SUPERSEDED

        if chosen.status != StageAssignmentStatus.PENDING:
            rows_to_restore.append(chosen)

    # Flush cancellations before restoring chosen rows to pending so the
    # partial unique index on (track_id, stage_id, user_id) cannot collide.
    db.flush()

    for chosen in rows_to_restore:
        chosen.status = StageAssignmentStatus.PENDING.value
        chosen.completed_at = None
        chosen.decision = None
        chosen.cancellation_reason = None

    db.flush()


def execute_reopen(
    db: Session,
    album: Album,
    track: Track,
    actor: User,
    target_stage_id: str,
    background_tasks: BackgroundTasks | None = None,
) -> list[str]:
    """Reopen a completed track to a specific stage.

    When the target is at or before the first delivery step the
    ``workflow_cycle`` increments (master delivery must be redone).
    When the target is after the delivery step (e.g. final_review)
    the cycle stays the same so the existing delivery remains current —
    only approval timestamps are cleared.
    """
    config = parse_workflow_config(album)
    steps = get_steps(config)
    target_step = get_step_by_id(steps, target_stage_id)

    if target_step is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Target stage '{target_stage_id}' not found in workflow.",
        )

    new_cycle = should_new_cycle(steps, target_step)

    # Collect reset info BEFORE mutating state
    resets = _collect_reopen_resets(steps, target_step, track, db, new_cycle=new_cycle)

    previous_status = track.status
    track.status = target_stage_id
    if new_cycle:
        track.workflow_cycle += 1
    track.rejection_mode = None

    # ------------------------------------------------------------------
    # Reset downstream state
    # ------------------------------------------------------------------
    target_order = target_step.order
    later_stage_ids = [s.id for s in steps if s.order > target_order]

    # 1) Reset stage assignments for all stages after the target
    _reset_downstream_stage_assignments(db, album, track, later_stage_ids)

    if new_cycle:
        # 2) Clear master delivery approval timestamps (old cycle)
        _clear_current_cycle_master_delivery_approvals(db, track, track.workflow_cycle - 1)
    else:
        # 2) Clear master delivery approval timestamps (same cycle)
        _clear_current_cycle_master_delivery_approvals(db, track)

    db.flush()

    log_track_event(
        db, track, actor,
        "track_reopened",
        from_status=previous_status,
        to_status=track.status,
        payload={
            "target_stage": target_stage_id,
            "workflow_cycle": track.workflow_cycle,
            "cycle_incremented": new_cycle,
            "resets": resets,
        },
    )

    if target_step.type == "review":
        prepare_review_assignments_for_stage_entry(
            db,
            album,
            track,
            target_step.id,
            background_tasks,
            actor,
        )
    else:
        assign_peer_reviewer_for_step(db, album, track, target_step, background_tasks, actor)

    # Notify relevant parties
    notify_targets = set(track_composer_actor_ids_for_notify(track, album, db, skip_user_id=actor.id))
    notify_targets.update(album_manager_user_ids(db, album))
    if album.mastering_engineer_id:
        notify_targets.add(album.mastering_engineer_id)
    notify_targets.discard(actor.id)

    if background_tasks:
        target_label = _step_label_zh(target_step)
        notify(
            db, list(notify_targets),
            "track_reopened",
            "曲目已重新开启",
            f"「{track.title}」已被重新开启到「{target_label}」（第 {track.workflow_cycle} 轮）。",
            related_track_id=track.id,
            background_tasks=background_tasks,
            album_id=track.album_id,
            webhook_context={"actor_id": actor.id, "actor_name": actor.display_name, "to_step": target_label},
        )

    return resets


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------


# Default workflow step IDs → Chinese labels for in-app notifications.
# Custom (user-defined) steps fall back to their stored ``label``.
_DEFAULT_STEP_LABELS_ZH: dict[str, str] = {
    "intake": "接收审核",
    "peer_review": "同行评审",
    "peer_revision": "同行修订",
    "producer_gate": "主催审批",
    "producer_revision": "主催修订",
    "producer_gate_revision": "主催修订",
    "mastering": "母带制作",
    "mastering_revision": "母带修订",
    "final_review": "终审",
    "final_revision": "终审修订",
}


def _step_label_zh(step: StepDef) -> str:
    """Translate a step label to Chinese for notifications.

    Falls back to the raw ``step.label`` for custom steps that aren't part
    of the default workflow.
    """
    return _DEFAULT_STEP_LABELS_ZH.get(step.id, step.label)


def _notify_transition(
    db: Session,
    album: Album,
    track: Track,
    from_step: StepDef,
    target: str,
    steps: list[StepDef],
    background_tasks: BackgroundTasks | None,
    actor: "User | None" = None,
) -> None:
    """Send a notification when a track transitions between steps."""
    from_label = _step_label_zh(from_step)
    actor_name = actor.display_name if actor else None
    actor_id = actor.id if actor else None

    if target in SPECIAL_TARGETS:
        target_labels = {
            "__completed": "已完成",
            "__rejected": "已拒绝",
            "__rejected_resubmittable": "已退回",
        }
        target_title, target_body = {
            "__completed": ("曲目已完成", f"「{track.title}」已通过所有审核。"),
            "__rejected": ("曲目已被拒绝", f"「{track.title}」已被拒绝。"),
            "__rejected_resubmittable": (
                "曲目已被退回",
                f"「{track.title}」已被退回，可以重新提交。",
            ),
        }.get(target, ("曲目状态变更", f"「{track.title}」状态已更新。"))
        webhook_context = {
            "actor_id": actor_id,
            "actor_name": actor_name,
            "from_step": from_label,
            "to_step": target_labels.get(target, target),
        }
        if target == "__rejected_resubmittable":
            webhook_context["composer_email_event"] = "revision_requested"
        notify_targets = set(track_composer_actor_ids_for_notify(track, album, db, skip_user_id=actor_id))
        notify_targets.update(album_manager_user_ids(db, album))
        notify_targets.discard(actor_id)
        notify(
            db,
            list(notify_targets),
            "track_status_changed",
            target_title,
            target_body,
            related_track_id=track.id,
            background_tasks=background_tasks,
            album_id=track.album_id,
            webhook_context=webhook_context,
        )
        return

    target_step = get_step_by_id(steps, target)
    if target_step is None:
        return

    # Notify the assignee of the target step. Submitter-targeted steps notify
    # every composer because any listed composer may perform composer-side work.
    assignee_ids: list[int] = []
    if target_step.type == "review":
        # Multi-reviewer stages: notify every reviewer currently assigned to the
        # target stage, not just the legacy single peer_reviewer_id column.
        assignee_ids = [
            assignment.user_id
            for assignment in review_active_assignments(db, track.id, target_step.id)
            if assignment.user_id != actor_id
        ]
    elif target_step.assignee_user_id:
        assignee_ids = [target_step.assignee_user_id]
    elif target_step.assignee_role == "submitter":
        assignee_ids = track_composer_actor_ids_for_notify(track, album, db, skip_user_id=actor_id)
    elif target_step.assignee_role == "producer":
        assignee_ids = list(album_manager_user_ids(db, album))
    else:
        assignee_id = resolve_assignee(album, track, target_step.assignee_role)
        assignee_ids = [assignee_id] if assignee_id is not None else []
    target_label = _step_label_zh(target_step)
    if assignee_ids:
        webhook_context = {
            "actor_id": actor_id,
            "actor_name": actor_name,
            "from_step": from_label,
            "to_step": target_label,
        }
        if target_step.type == "revision" and target_step.assignee_role == "submitter":
            webhook_context["composer_email_event"] = "revision_requested"
        notify(
            db,
            assignee_ids,
            "track_status_changed",
            f"曲目进入「{target_label}」",
            f"「{track.title}」已进入「{target_label}」阶段。",
            related_track_id=track.id,
            background_tasks=background_tasks,
            album_id=track.album_id,
            webhook_context=webhook_context,
        )
