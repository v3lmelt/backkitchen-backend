from datetime import datetime, timedelta, timezone

from app.anon import fnv1a_anon_token
from app.models.comment import Comment
from app.models.issue import Issue, IssueMarker, IssuePhase, IssueSeverity, IssueStatus, MarkerType
from app.models.master_delivery import MasterDelivery
from app.models.track_share_link import TrackShareLink


def test_share_link_lifecycle_and_privacy(client, db_session, factory, auth_headers):
    producer = factory.user(role="producer", display_name="Producer Kira")
    member = factory.user(role="member", display_name="Composer Nova")
    reviewer = factory.user(role="member", display_name="Reviewer Sora")
    me = factory.user(role="mastering_engineer", display_name="Engineer Echo")
    album = factory.album(producer=producer, mastering_engineer=me, members=[member, reviewer])
    track = factory.track(
        album=album,
        submitter=member,
        peer_reviewer=reviewer,
        status="final_review",
    )
    track.title = "Moonlit Tea Party"
    track.artist = "Nova"
    track.mastering_notes = "SECRET_MASTERING_NOTES_DO_NOT_LEAK"
    db_session.commit()

    # Confirmed current-cycle master delivery
    master_path = factory._audio_file("master_v1", ".wav")
    delivery = MasterDelivery(
        track_id=track.id,
        workflow_cycle=track.workflow_cycle,
        delivery_number=1,
        file_path=master_path,
        storage_backend="local",
        delivery_kind="file",
        delivery_message="Master ready for check",
        uploaded_by_id=me.id,
        confirmed_at=datetime.now(timezone.utc),
    )
    db_session.add(delivery)
    db_session.commit()

    # Public peer issue with both public and internal comments
    pub_issue = Issue(
        track_id=track.id,
        local_number=1,
        author_id=reviewer.id,
        phase=IssuePhase.PEER.value,
        workflow_cycle=1,
        title="",
        description="Hi-hat too sharp at 0:12",
        severity=IssueSeverity.MINOR,
        status=IssueStatus.OPEN,
    )
    db_session.add(pub_issue)
    db_session.flush()
    db_session.add(
        IssueMarker(
            issue_id=pub_issue.id,
            marker_type=MarkerType.POINT,
            time_start=12.0,
        )
    )
    db_session.add(
        Comment(
            issue_id=pub_issue.id,
            author_id=reviewer.id,
            content="Public follow-up note",
            visibility="public",
        )
    )
    db_session.add(
        Comment(
            issue_id=pub_issue.id,
            author_id=producer.id,
            content="INTERNAL_SECRET_COMMENT",
            visibility="internal",
        )
    )

    # Internal-only issues (must NEVER appear in share view)
    internal_issue = Issue(
        track_id=track.id,
        local_number=2,
        author_id=reviewer.id,
        phase=IssuePhase.PEER.value,
        workflow_cycle=1,
        title="",
        description="INTERNAL_PENDING_DISCUSSION",
        severity=IssueSeverity.MAJOR,
        status=IssueStatus.PENDING_DISCUSSION,
    )
    resolved_internal = Issue(
        track_id=track.id,
        local_number=3,
        author_id=reviewer.id,
        phase=IssuePhase.PEER.value,
        workflow_cycle=1,
        title="",
        description="INTERNAL_RESOLVED_ONLY",
        severity=IssueSeverity.MINOR,
        status=IssueStatus.INTERNAL_RESOLVED,
    )
    db_session.add_all([internal_issue, resolved_internal])
    db_session.commit()

    # Non-manager cannot create share link
    forbidden = client.post(
        f"/api/tracks/{track.id}/share-links",
        headers=auth_headers(member),
        json={"expires_in_days": 30, "allow_master": True},
    )
    assert forbidden.status_code == 403

    # Producer creates share link
    created = client.post(
        f"/api/tracks/{track.id}/share-links",
        headers=auth_headers(producer),
        json={"expires_in_days": 30, "allow_master": True},
    )
    assert created.status_code == 201
    link = created.json()
    token = link["token"]
    assert link["is_active"] is True
    assert link["allow_master"] is True
    assert link["expires_at"] is not None
    assert link["access_count"] == 0
    assert link["last_accessed_at"] is None

    # Public guest loads share view WITHOUT auth header
    public_res = client.get(f"/api/share/{token}")
    assert public_res.status_code == 200

    # Read receipt incremented once on view, NOT on audio streaming
    links_after_view = client.get(
        f"/api/tracks/{track.id}/share-links",
        headers=auth_headers(producer),
    )
    assert links_after_view.status_code == 200
    assert links_after_view.json()[0]["access_count"] == 1
    assert links_after_view.json()[0]["last_accessed_at"] is not None
    body = public_res.json()
    assert body["title"] == "Moonlit Tea Party"
    assert body["has_source_audio"] is True
    assert body["has_master_audio"] is True
    assert body["master_delivery_number"] == 1
    assert "mastering_notes" not in body
    assert "SECRET_MASTERING_NOTES_DO_NOT_LEAK" not in public_res.text

    # Only the public issue is returned, peer reviewer is anonymized, internal comment excluded
    assert len(body["issues"]) == 1
    issue_data = body["issues"][0]
    assert issue_data["description"] == "Hi-hat too sharp at 0:12"
    assert issue_data["author_name"] == f"#{fnv1a_anon_token(reviewer.id)}"
    assert issue_data["is_anonymous"] is True
    assert "Reviewer Sora" not in public_res.text
    assert "INTERNAL_SECRET_COMMENT" not in public_res.text
    assert "INTERNAL_PENDING_DISCUSSION" not in public_res.text
    assert "INTERNAL_RESOLVED_ONLY" not in public_res.text
    assert len(issue_data["comments"]) == 1
    assert issue_data["comments"][0]["content"] == "Public follow-up note"
    assert issue_data["comments"][0]["author_name"] == f"#{fnv1a_anon_token(reviewer.id)}"

    # Audio endpoints work without auth
    src_audio = client.get(f"/api/share/{token}/source-audio")
    assert src_audio.status_code == 200
    assert src_audio.content == b"RIFFdemo"

    master_audio = client.get(f"/api/share/{token}/master-audio")
    assert master_audio.status_code == 200
    assert master_audio.content == b"RIFFdemo"

    # Revoking link immediately returns 410 Gone
    revoked = client.delete(
        f"/api/tracks/{track.id}/share-links/{link['id']}",
        headers=auth_headers(producer),
    )
    assert revoked.status_code == 200
    assert revoked.json()["is_active"] is False

    gone_res = client.get(f"/api/share/{token}")
    assert gone_res.status_code == 410


def test_share_link_master_gating_and_expiry(client, db_session, factory, auth_headers):
    producer = factory.user(role="producer")
    member = factory.user(role="member")
    me = factory.user(role="mastering_engineer")
    album = factory.album(producer=producer, mastering_engineer=me, members=[member])
    track = factory.track(album=album, submitter=member, status="mastering")

    # Even if a delivery exists in mastering, master audio must NOT be exposed before final_review/completed
    delivery = MasterDelivery(
        track_id=track.id,
        workflow_cycle=1,
        delivery_number=1,
        file_path=factory._audio_file("m_draft", ".wav"),
        storage_backend="local",
        delivery_kind="file",
        uploaded_by_id=me.id,
        confirmed_at=datetime.now(timezone.utc),
    )
    db_session.add(delivery)
    db_session.commit()

    created = client.post(
        f"/api/tracks/{track.id}/share-links",
        headers=auth_headers(producer),
        json={"expires_in_days": 7, "allow_master": True},
    )
    assert created.status_code == 201
    token = created.json()["token"]

    view = client.get(f"/api/share/{token}")
    assert view.status_code == 200
    assert view.json()["has_master_audio"] is False
    assert client.get(f"/api/share/{token}/master-audio").status_code == 404

    # Force-expire the link and verify 410
    row = db_session.get(TrackShareLink, created.json()["id"])
    row.expires_at = datetime.now(timezone.utc) - timedelta(hours=1)
    db_session.commit()
    assert client.get(f"/api/share/{token}").status_code == 410
