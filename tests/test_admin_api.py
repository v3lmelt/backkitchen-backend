from datetime import datetime, timezone

from sqlalchemy import select

from app.models.admin_audit_log import AdminAuditLog
from app.models.album_member import AlbumMember
from app.models.circle import Circle, CircleMember
from app.models.reopen_request import ReopenRequest
from app.models.stage_assignment import StageAssignment
from app.models.track import Track, TrackStatus


def test_list_users_unauthenticated(client):
    response = client.get("/api/admin/users")
    assert response.status_code == 401


def test_list_users_requires_admin(client, factory, auth_headers):
    member = factory.user(role="member")
    response = client.get("/api/admin/users", headers=auth_headers(member))
    assert response.status_code == 403


def test_list_users_as_admin(client, factory, auth_headers):
    admin_user = factory.user(username="admin", is_admin=True)
    u1 = factory.user(username="alice")
    u2 = factory.user(username="bob")
    response = client.get("/api/admin/users", headers=auth_headers(admin_user))
    assert response.status_code == 200
    data = response.json()
    ids = {u["id"] for u in data}
    assert {admin_user.id, u1.id, u2.id} <= ids
    # Response must include is_admin field
    for u in data:
        assert "is_admin" in u


def test_update_role_as_admin(client, factory, auth_headers):
    admin_user = factory.user(username="admin", is_admin=True)
    target = factory.user(username="target", role="member")
    response = client.patch(
        f"/api/admin/users/{target.id}",
        headers=auth_headers(admin_user),
        json={"role": "producer"},
    )
    assert response.status_code == 200
    assert response.json()["role"] == "producer"


def test_update_is_admin_as_admin(client, factory, auth_headers):
    admin_user = factory.user(username="admin", is_admin=True)
    target = factory.user(username="target")
    response = client.patch(
        f"/api/admin/users/{target.id}",
        headers=auth_headers(admin_user),
        json={"is_admin": True},
    )
    assert response.status_code == 200
    assert response.json()["is_admin"] is True


def test_update_email_verified_as_admin(client, factory, auth_headers):
    admin_user = factory.user(username="admin", is_admin=True)
    target = factory.user(username="target")
    response = client.patch(
        f"/api/admin/users/{target.id}",
        headers=auth_headers(admin_user),
        json={"email_verified": True},
    )
    assert response.status_code == 200
    assert response.json()["email_verified"] is True


def test_update_user_not_found(client, factory, auth_headers):
    admin_user = factory.user(username="admin", is_admin=True)
    response = client.patch(
        "/api/admin/users/99999",
        headers=auth_headers(admin_user),
        json={"role": "producer"},
    )
    assert response.status_code == 404


def test_delete_user_as_admin(client, factory, auth_headers):
    admin_user = factory.user(username="admin", is_admin=True, role="producer")
    target = factory.user(username="todelete")
    response = client.delete(
        f"/api/admin/users/{target.id}",
        headers=auth_headers(admin_user),
    )
    assert response.status_code == 204
    # Confirm gone (GET /api/users/{id} requires producer or self)
    get_resp = client.get(f"/api/users/{target.id}", headers=auth_headers(admin_user))
    assert get_resp.status_code == 404


def test_delete_self_forbidden(client, factory, auth_headers):
    admin_user = factory.user(username="admin", is_admin=True)
    response = client.delete(
        f"/api/admin/users/{admin_user.id}",
        headers=auth_headers(admin_user),
    )
    assert response.status_code == 400


def test_non_admin_cannot_patch(client, factory, auth_headers):
    member = factory.user(role="member", username="member1")
    target = factory.user(username="target")
    response = client.patch(
        f"/api/admin/users/{target.id}",
        headers=auth_headers(member),
        json={"role": "producer"},
    )
    assert response.status_code == 403


def test_non_admin_cannot_delete(client, factory, auth_headers):
    member = factory.user(role="member", username="member1")
    target = factory.user(username="target")
    response = client.delete(
        f"/api/admin/users/{target.id}",
        headers=auth_headers(member),
    )
    assert response.status_code == 403


def test_suspend_user_revokes_existing_session(client, factory, auth_headers):
    admin_user = factory.user(username="admin", admin_role="operator", is_admin=True)
    target = factory.user(username="target")

    response = client.post(
        f"/api/admin/users/{target.id}/suspend",
        headers=auth_headers(admin_user),
        json={"reason": "Policy violation"},
    )
    assert response.status_code == 200
    assert response.json()["suspended_at"] is not None

    me_response = client.get("/api/auth/me", headers=auth_headers(target))
    assert me_response.status_code == 401


def test_transfer_ownership_allows_soft_delete_after_active_assets(client, db_session, factory, auth_headers):
    admin_user = factory.user(username="admin", admin_role="superadmin", is_admin=True)
    source = factory.user(username="source", role="producer")
    target = factory.user(username="target", role="producer")
    mastering = factory.user(username="master", role="producer")

    circle = Circle(name="Ops Circle", description=None, website=None, created_by=source.id)
    db_session.add(circle)
    db_session.flush()
    db_session.add(CircleMember(circle_id=circle.id, user_id=source.id, role="owner"))
    db_session.commit()

    album = factory.album(producer=source, mastering_engineer=mastering, members=[source], title="Owned Album")
    factory.track(album=album, submitter=source, status="intake")

    delete_before = client.delete(
        f"/api/admin/users/{source.id}",
        headers=auth_headers(admin_user),
    )
    assert delete_before.status_code == 409

    transfer = client.post(
        f"/api/admin/users/{source.id}/transfer-ownership",
        headers=auth_headers(admin_user),
        json={"target_user_id": target.id, "reason": "Owner left"},
    )
    assert transfer.status_code == 200
    assert transfer.json()["albums"] == 1
    assert transfer.json()["circles"] == 1

    db_session.expire_all()
    assert db_session.get(Circle, circle.id).created_by == target.id
    assert db_session.scalar(
        select(CircleMember.role).where(
            CircleMember.circle_id == circle.id,
            CircleMember.user_id == source.id,
        )
    ) == "member"
    assert db_session.scalar(
        select(CircleMember.role).where(
            CircleMember.circle_id == circle.id,
            CircleMember.user_id == target.id,
        )
    ) == "owner"
    assert db_session.query(AlbumMember).filter_by(
        album_id=album.id,
        user_id=target.id,
    ).count() == 1

    delete_after = client.delete(
        f"/api/admin/users/{source.id}",
        headers=auth_headers(admin_user),
    )
    assert delete_after.status_code == 204


def test_transfer_ownership_deduplicates_overlapping_album_memberships(
    client,
    db_session,
    factory,
    auth_headers,
):
    admin_user = factory.user(username="admin", admin_role="superadmin", is_admin=True)
    source = factory.user(username="source", role="producer")
    target = factory.user(username="target", role="producer")

    new_membership_album = factory.album(
        producer=source,
        mastering_engineer=source,
        members=[source],
        title="New Target Membership",
    )
    factory.track(album=new_membership_album, submitter=source, status="intake")
    factory.track(album=new_membership_album, submitter=source, status="peer_review")

    existing_membership_album = factory.album(
        producer=source,
        mastering_engineer=source,
        members=[source, target],
        title="Existing Target Membership",
    )
    factory.track(album=existing_membership_album, submitter=source, status="intake")

    response = client.post(
        f"/api/admin/users/{source.id}/transfer-ownership",
        headers=auth_headers(admin_user),
        json={"target_user_id": target.id, "reason": "Owner left"},
    )

    assert response.status_code == 200
    assert response.json()["albums"] == 2
    assert response.json()["mastering_albums"] == 2
    assert response.json()["active_tracks"] == 3

    db_session.expire_all()
    for album in [new_membership_album, existing_membership_album]:
        refreshed_album = db_session.get(type(album), album.id)
        assert refreshed_album.producer_id == target.id
        assert refreshed_album.mastering_engineer_id == target.id
        assert db_session.query(AlbumMember).filter_by(
            album_id=album.id,
            user_id=target.id,
        ).count() == 1


def test_admin_audit_log_returns_user_governance_actions(client, factory, auth_headers):
    admin_user = factory.user(username="admin", admin_role="operator", is_admin=True)
    target = factory.user(username="target")

    client.post(
        f"/api/admin/users/{target.id}/suspend",
        headers=auth_headers(admin_user),
        json={"reason": "Security incident"},
    )

    response = client.get("/api/admin/audit-log", headers=auth_headers(admin_user))
    assert response.status_code == 200
    assert response.json()[0]["action"] == "user_suspended"
    assert response.json()[0]["target_user"]["id"] == target.id


def test_admin_album_tracks_include_archived_and_rejected(client, db_session, factory, auth_headers):
    admin_user = factory.user(username="admin", admin_role="viewer", is_admin=True)
    producer = factory.user(username="producer", role="producer")
    mastering = factory.user(username="master", role="producer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[producer], title="Mixed Album")

    active_track = factory.track(album=album, submitter=producer, status="intake")
    rejected_track = factory.track(album=album, submitter=producer, status=TrackStatus.REJECTED.value)
    archived_track = factory.track(album=album, submitter=producer, status=TrackStatus.COMPLETED.value)
    archived_track.archived_at = active_track.created_at
    db_session.commit()

    response = client.get(
        f"/api/admin/albums/{album.id}/tracks",
        headers=auth_headers(admin_user),
    )
    assert response.status_code == 200
    returned_ids = {item["id"] for item in response.json()}
    assert {active_track.id, rejected_track.id, archived_track.id} <= returned_ids


def test_dashboard_exposes_reopen_and_audit_metrics(client, db_session, factory, auth_headers):
    admin_user = factory.user(username="admin", admin_role="operator", is_admin=True)
    producer = factory.user(username="producer", role="producer")
    mastering = factory.user(username="master", role="producer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[producer], title="Metrics Album")
    completed_track = factory.track(album=album, submitter=producer, status=TrackStatus.COMPLETED.value)

    db_session.add(
        ReopenRequest(
            track_id=completed_track.id,
            requested_by_id=producer.id,
            target_stage_id="intake",
            reason="Need revisions",
            status="pending",
        )
    )
    db_session.commit()

    client.post(
        f"/api/admin/users/{producer.id}/suspend",
        headers=auth_headers(admin_user),
        json={"reason": "Temporary hold"},
    )

    response = client.get("/api/admin/dashboard", headers=auth_headers(admin_user))
    assert response.status_code == 200
    body = response.json()
    assert body["pending_reopen_requests"] == 1
    assert body["suspended_users"] == 1
    assert body["recent_audits"][0]["action"] == "user_suspended"


def test_admin_force_status_prepares_review_assignments_without_duplicate_active_rows(
    client,
    db_session,
    factory,
    auth_headers,
):
    admin_user = factory.user(username="admin", admin_role="operator", is_admin=True)
    producer = factory.user(username="producer", role="producer")
    mastering = factory.user(username="master", role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer_a = factory.user(username="reviewer-a")
    reviewer_b = factory.user(username="reviewer-b")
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
                "required_reviewer_count": 2,
                "transitions": {"pass": "mastering"},
            },
            {
                "id": "mastering",
                "label": "Mastering",
                "type": "delivery",
                "assignee_role": "mastering_engineer",
                "order": 1,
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
    track = factory.track(album=album, submitter=submitter, status="mastering", peer_reviewer=reviewer_a)
    now = datetime.now(timezone.utc)
    db_session.add_all([
        StageAssignment(
            track_id=track.id,
            stage_id="peer_review",
            user_id=reviewer_a.id,
            status="completed",
            decision="pass",
            assigned_at=now,
            completed_at=now,
        ),
        StageAssignment(
            track_id=track.id,
            stage_id="peer_review",
            user_id=reviewer_b.id,
            status="pending",
            assigned_at=now,
        ),
    ])
    db_session.commit()

    response = client.post(
        f"/api/admin/tracks/{track.id}/force-status",
        headers=auth_headers(admin_user),
        json={"new_status": "peer_review", "reason": "Recheck reviews"},
    )

    assert response.status_code == 200
    assignments = db_session.scalars(
        select(StageAssignment)
        .where(
            StageAssignment.track_id == track.id,
            StageAssignment.stage_id == "peer_review",
            StageAssignment.status.in_(["pending", "completed"]),
        )
        .order_by(StageAssignment.user_id.asc())
    ).all()
    assert len(assignments) == 2
    assert {assignment.user_id for assignment in assignments} == {
        reviewer_a.id,
        reviewer_b.id,
    }
    assert all(assignment.status == "pending" for assignment in assignments)


def test_admin_reassign_cancels_completed_and_pending_assignments_before_new_assignment(
    client,
    db_session,
    factory,
    auth_headers,
):
    admin_user = factory.user(username="admin", admin_role="operator", is_admin=True)
    producer = factory.user(username="producer", role="producer")
    mastering = factory.user(username="master", role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer_a = factory.user(username="reviewer-a")
    reviewer_b = factory.user(username="reviewer-b")
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter, reviewer_a, reviewer_b],
    )
    track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=reviewer_a)
    now = datetime.now(timezone.utc)
    old_completed = StageAssignment(
        track_id=track.id,
        stage_id="peer_review",
        user_id=reviewer_a.id,
        status="completed",
        decision="pass",
        assigned_at=now,
        completed_at=now,
    )
    old_pending = StageAssignment(
        track_id=track.id,
        stage_id="peer_review",
        user_id=reviewer_b.id,
        status="pending",
        assigned_at=now,
    )
    db_session.add_all([old_completed, old_pending])
    db_session.commit()

    response = client.post(
        f"/api/admin/tracks/{track.id}/reassign",
        headers=auth_headers(admin_user),
        json={"user_ids": [reviewer_a.id], "reason": "Restart review"},
    )

    assert response.status_code == 200
    assignments = db_session.scalars(
        select(StageAssignment)
        .where(
            StageAssignment.track_id == track.id,
            StageAssignment.stage_id == "peer_review",
        )
        .order_by(StageAssignment.id.asc())
    ).all()
    assert [
        (assignment.user_id, assignment.status, assignment.cancellation_reason)
        for assignment in assignments
    ] == [
        (reviewer_a.id, "cancelled", "reassigned"),
        (reviewer_b.id, "cancelled", "reassigned"),
        (reviewer_a.id, "pending", None),
    ]


def latest_audit_reason(db_session, action: str) -> str | None:
    audit = db_session.scalar(
        select(AdminAuditLog)
        .where(AdminAuditLog.action == action)
        .order_by(AdminAuditLog.id.desc())
        .limit(1)
    )
    assert audit is not None
    return audit.reason


def test_admin_track_actions_accept_missing_or_blank_reasons(
    client,
    db_session,
    factory,
    auth_headers,
):
    admin_user = factory.user(username="admin-track-ops", admin_role="operator", is_admin=True)
    producer = factory.user(username="track-ops-producer", role="producer")
    mastering = factory.user(username="track-ops-master", role="mastering_engineer")
    submitter = factory.user(username="track-ops-submitter")
    reviewer = factory.user(username="track-ops-reviewer")
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter, reviewer],
    )

    force_track = factory.track(album=album, submitter=submitter, status="intake")
    force_response = client.post(
        f"/api/admin/tracks/{force_track.id}/force-status",
        headers=auth_headers(admin_user),
        json={"new_status": "peer_review"},
    )
    assert force_response.status_code == 200
    assert latest_audit_reason(db_session, "track_force_status") is None

    reassign_track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=reviewer)
    reassign_response = client.post(
        f"/api/admin/tracks/{reassign_track.id}/reassign",
        headers=auth_headers(admin_user),
        json={"user_ids": [reviewer.id], "reason": "   "},
    )
    assert reassign_response.status_code == 200
    assert latest_audit_reason(db_session, "track_reassigned") is None

    reopen_track = factory.track(album=album, submitter=submitter, status=TrackStatus.COMPLETED.value)
    reopen_response = client.post(
        f"/api/admin/tracks/{reopen_track.id}/reopen",
        headers=auth_headers(admin_user),
        json={"target_stage_id": "peer_review", "reason": ""},
    )
    assert reopen_response.status_code == 200
    assert latest_audit_reason(db_session, "track_reopened") is None

    archive_track = factory.track(album=album, submitter=submitter, status="intake")
    archive_response = client.post(
        f"/api/admin/tracks/{archive_track.id}/archive",
        headers=auth_headers(admin_user),
        json={},
    )
    assert archive_response.status_code == 200
    assert latest_audit_reason(db_session, "track_archived") is None

    restore_response = client.post(
        f"/api/admin/tracks/{archive_track.id}/restore",
        headers=auth_headers(admin_user),
        json={"reason": "\t"},
    )
    assert restore_response.status_code == 200
    assert latest_audit_reason(db_session, "track_restored") is None

    delete_track = factory.track(album=album, submitter=submitter, status="intake")
    delete_response = client.delete(
        f"/api/admin/tracks/{delete_track.id}?reason=+",
        headers=auth_headers(admin_user),
    )
    assert delete_response.status_code == 204
    assert latest_audit_reason(db_session, "track_deleted") is None


def test_admin_user_governance_still_requires_reason(client, factory, auth_headers):
    admin_user = factory.user(username="admin-user-ops", admin_role="operator", is_admin=True)
    target = factory.user(username="reason-required")

    response = client.post(
        f"/api/admin/users/{target.id}/suspend",
        headers=auth_headers(admin_user),
        json={},
    )

    assert response.status_code == 422


def test_admin_archive_and_restore_track_expose_archived_at(
    client,
    factory,
    auth_headers,
):
    admin_user = factory.user(username="admin-archive-read", admin_role="operator", is_admin=True)
    producer = factory.user(username="archive-read-producer", role="producer")
    mastering = factory.user(username="archive-read-master", role="mastering_engineer")
    submitter = factory.user(username="archive-read-submitter")
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[producer, submitter],
    )
    track = factory.track(album=album, submitter=submitter, status="intake")

    archive_resp = client.post(
        f"/api/admin/tracks/{track.id}/archive",
        headers=auth_headers(admin_user),
        json={"reason": "Out of scope"},
    )
    assert archive_resp.status_code == 200
    assert archive_resp.json()["archived_at"] is not None

    detail_resp = client.get(
        f"/api/tracks/{track.id}",
        headers=auth_headers(producer),
    )
    assert detail_resp.status_code == 200
    assert detail_resp.json()["track"]["archived_at"] is not None

    list_resp = client.get(
        f"/api/admin/albums/{album.id}/tracks",
        headers=auth_headers(admin_user),
    )
    assert list_resp.status_code == 200
    listed = {item["id"]: item for item in list_resp.json()}
    assert listed[track.id]["archived_at"] is not None

    restore_resp = client.post(
        f"/api/admin/tracks/{track.id}/restore",
        headers=auth_headers(admin_user),
        json={"reason": "Back in scope"},
    )
    assert restore_resp.status_code == 200
    assert restore_resp.json()["archived_at"] is None

    restored_detail = client.get(
        f"/api/tracks/{track.id}",
        headers=auth_headers(producer),
    )
    assert restored_detail.status_code == 200
    assert restored_detail.json()["track"]["archived_at"] is None

    restored_list = client.get(
        f"/api/admin/albums/{album.id}/tracks",
        headers=auth_headers(admin_user),
    )
    assert restored_list.status_code == 200
    restored_items = {item["id"]: item for item in restored_list.json()}
    assert restored_items[track.id]["archived_at"] is None


def test_hard_delete_track_after_admin_archive_preserves_audit_log(
    client,
    db_session,
    factory,
    auth_headers,
):
    admin_user = factory.user(username="admin-del-audit", admin_role="operator", is_admin=True)
    producer = factory.user(username="del-audit-producer", role="producer")
    mastering = factory.user(username="del-audit-master", role="mastering_engineer")
    submitter = factory.user(username="del-audit-submitter")
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[producer, submitter],
    )

    admin_del_track = factory.track(album=album, submitter=submitter, status="intake")
    route_del_track = factory.track(album=album, submitter=submitter, status="intake")
    assert admin_del_track.id != route_del_track.id

    archive_resp1 = client.post(
        f"/api/admin/tracks/{admin_del_track.id}/archive",
        headers=auth_headers(admin_user),
        json={"reason": "Archive before admin delete"},
    )
    assert archive_resp1.status_code == 200
    archive_audit1 = db_session.scalar(
        select(AdminAuditLog)
        .where(
            AdminAuditLog.action == "track_archived",
            AdminAuditLog.entity_id == admin_del_track.id,
        )
        .order_by(AdminAuditLog.id.desc())
    )
    assert archive_audit1 is not None
    assert archive_audit1.track_id == admin_del_track.id
    archive_audit1_id = archive_audit1.id
    admin_del_track_id = admin_del_track.id

    del_resp1 = client.delete(
        f"/api/admin/tracks/{admin_del_track_id}",
        headers=auth_headers(admin_user),
    )
    assert del_resp1.status_code == 204

    db_session.expire_all()
    assert db_session.get(Track, admin_del_track_id) is None
    kept_audit1 = db_session.get(AdminAuditLog, archive_audit1_id)
    assert kept_audit1 is not None
    assert kept_audit1.track_id is None
    assert kept_audit1.entity_id == admin_del_track_id

    archive_resp2 = client.post(
        f"/api/admin/tracks/{route_del_track.id}/archive",
        headers=auth_headers(admin_user),
        json={"reason": "Archive before producer delete"},
    )
    assert archive_resp2.status_code == 200
    archive_audit2 = db_session.scalar(
        select(AdminAuditLog)
        .where(
            AdminAuditLog.action == "track_archived",
            AdminAuditLog.entity_id == route_del_track.id,
        )
        .order_by(AdminAuditLog.id.desc())
    )
    assert archive_audit2 is not None
    assert archive_audit2.track_id == route_del_track.id
    archive_audit2_id = archive_audit2.id
    route_del_track_id = route_del_track.id

    del_resp2 = client.delete(
        f"/api/tracks/{route_del_track_id}",
        headers=auth_headers(producer),
    )
    assert del_resp2.status_code == 204

    db_session.expire_all()
    assert db_session.get(Track, route_del_track_id) is None
    kept_audit2 = db_session.get(AdminAuditLog, archive_audit2_id)
    assert kept_audit2 is not None
    assert kept_audit2.track_id is None
    assert kept_audit2.entity_id == route_del_track_id
