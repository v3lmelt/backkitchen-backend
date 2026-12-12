from datetime import datetime, timedelta, timezone

from app.anon import fnv1a_anon_token
from app.models.comment import Comment
from app.models.comment_image import CommentImage
from app.models.issue import Issue, IssueMarker, IssuePhase, IssueSeverity, IssueStatus, MarkerType
from app.models.issue_image import IssueImage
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


def test_share_link_issue_and_comment_images(client, db_session, factory, auth_headers, upload_dir):
    producer = factory.user(role="producer", display_name="Producer Kira")
    member = factory.user(role="member", display_name="Composer Nova")
    reviewer = factory.user(role="member", display_name="Reviewer Sora")
    me = factory.user(role="mastering_engineer", display_name="Engineer Echo")
    album = factory.album(producer=producer, mastering_engineer=me, members=[member, reviewer])
    track = factory.track(album=album, submitter=member, peer_reviewer=reviewer, status="peer_review")
    other_track = factory.track(album=album, submitter=member, peer_reviewer=reviewer, status="peer_review")

    issue_img_dir = upload_dir / "issue_images"
    comment_img_dir = upload_dir / "comment_images"
    issue_img_dir.mkdir(parents=True, exist_ok=True)
    comment_img_dir.mkdir(parents=True, exist_ok=True)

    pub_issue_bytes = b"\x89PNG\r\n\x1a\npublic-issue-image"
    pub_comment_bytes = b"\x89PNG\r\n\x1a\npublic-comment-image"
    (issue_img_dir / "pub_issue.png").write_bytes(pub_issue_bytes)
    (comment_img_dir / "pub_comment.png").write_bytes(pub_comment_bytes)
    (comment_img_dir / "internal_comment.png").write_bytes(b"\x89PNG\r\n\x1a\nsecret-comment")
    (issue_img_dir / "pending_issue.png").write_bytes(b"\x89PNG\r\n\x1a\nsecret-pending")
    (comment_img_dir / "pending_comment.png").write_bytes(b"\x89PNG\r\n\x1a\nsecret-pending-c")
    (issue_img_dir / "internal_resolved.png").write_bytes(b"\x89PNG\r\n\x1a\nsecret-ir")
    (comment_img_dir / "internal_resolved_c.png").write_bytes(b"\x89PNG\r\n\x1a\nsecret-ir-c")
    (issue_img_dir / "other_track.png").write_bytes(b"\x89PNG\r\n\x1a\nother-track")
    (comment_img_dir / "other_track_c.png").write_bytes(b"\x89PNG\r\n\x1a\nother-track-c")
    (upload_dir.parent / "outside.png").write_bytes(b"\x89PNG\r\n\x1a\noutside-secret")

    # Public issue with image + public comment image + internal comment image
    pub_issue = Issue(
        track_id=track.id,
        local_number=1,
        author_id=reviewer.id,
        phase=IssuePhase.PEER.value,
        workflow_cycle=1,
        title="",
        description="Spectrogram spike around 8kHz",
        severity=IssueSeverity.MINOR,
        status=IssueStatus.OPEN,
    )
    db_session.add(pub_issue)
    db_session.flush()
    pub_issue_img = IssueImage(issue_id=pub_issue.id, file_path="issue_images/pub_issue.png")
    pub_comment = Comment(
        issue_id=pub_issue.id,
        author_id=reviewer.id,
        content="See attached EQ curve",
        visibility="public",
    )
    internal_comment = Comment(
        issue_id=pub_issue.id,
        author_id=producer.id,
        content="Internal note with image",
        visibility="internal",
    )
    db_session.add_all([pub_issue_img, pub_comment, internal_comment])
    db_session.flush()
    pub_comment_img = CommentImage(comment_id=pub_comment.id, file_path="comment_images/pub_comment.png")
    internal_comment_img = CommentImage(comment_id=internal_comment.id, file_path="comment_images/internal_comment.png")
    db_session.add_all([pub_comment_img, internal_comment_img])

    # Path-traversal DB record on a public issue (must be rejected with 404)
    traversal_issue = Issue(
        track_id=track.id,
        local_number=2,
        author_id=producer.id,
        phase=IssuePhase.PRODUCER.value,
        workflow_cycle=1,
        title="",
        description="Traversal guard check",
        severity=IssueSeverity.MINOR,
        status=IssueStatus.OPEN,
    )
    db_session.add(traversal_issue)
    db_session.flush()
    traversal_img = IssueImage(issue_id=traversal_issue.id, file_path="../outside.png")
    db_session.add(traversal_img)

    # Hidden issues (pending_discussion + internal_resolved) with images & public comments
    pending_issue = Issue(
        track_id=track.id,
        local_number=3,
        author_id=reviewer.id,
        phase=IssuePhase.PEER.value,
        workflow_cycle=1,
        title="",
        description="Pending internal discussion",
        severity=IssueSeverity.MAJOR,
        status=IssueStatus.PENDING_DISCUSSION,
    )
    internal_resolved_issue = Issue(
        track_id=track.id,
        local_number=4,
        author_id=reviewer.id,
        phase=IssuePhase.PEER.value,
        workflow_cycle=1,
        title="",
        description="Internal resolved only",
        severity=IssueSeverity.MINOR,
        status=IssueStatus.INTERNAL_RESOLVED,
    )
    db_session.add_all([pending_issue, internal_resolved_issue])
    db_session.flush()
    pending_issue_img = IssueImage(issue_id=pending_issue.id, file_path="issue_images/pending_issue.png")
    pending_comment = Comment(
        issue_id=pending_issue.id,
        author_id=reviewer.id,
        content="Comment under pending issue",
        visibility="public",
    )
    ir_issue_img = IssueImage(issue_id=internal_resolved_issue.id, file_path="issue_images/internal_resolved.png")
    ir_comment = Comment(
        issue_id=internal_resolved_issue.id,
        author_id=reviewer.id,
        content="Comment under internal resolved issue",
        visibility="public",
    )
    db_session.add_all([pending_issue_img, pending_comment, ir_issue_img, ir_comment])
    db_session.flush()
    pending_comment_img = CommentImage(comment_id=pending_comment.id, file_path="comment_images/pending_comment.png")
    ir_comment_img = CommentImage(comment_id=ir_comment.id, file_path="comment_images/internal_resolved_c.png")
    db_session.add_all([pending_comment_img, ir_comment_img])

    # Another track's public issue and comment images (cross-track IDOR check)
    other_issue = Issue(
        track_id=other_track.id,
        local_number=1,
        author_id=producer.id,
        phase=IssuePhase.PRODUCER.value,
        workflow_cycle=1,
        title="",
        description="Other track issue",
        severity=IssueSeverity.MINOR,
        status=IssueStatus.OPEN,
    )
    db_session.add(other_issue)
    db_session.flush()
    other_issue_img = IssueImage(issue_id=other_issue.id, file_path="issue_images/other_track.png")
    other_comment = Comment(
        issue_id=other_issue.id,
        author_id=producer.id,
        content="Other track comment",
        visibility="public",
    )
    db_session.add_all([other_issue_img, other_comment])
    db_session.flush()
    other_comment_img = CommentImage(comment_id=other_comment.id, file_path="comment_images/other_track_c.png")
    db_session.add(other_comment_img)
    db_session.commit()

    created = client.post(
        f"/api/tracks/{track.id}/share-links",
        headers=auth_headers(producer),
        json={"expires_in_days": 30, "allow_master": False},
    )
    assert created.status_code == 201
    link_id = created.json()["id"]
    token = created.json()["token"]

    # 1. Shared track JSON returns 200 with share-scoped image URLs
    view_res = client.get(f"/api/share/{token}")
    assert view_res.status_code == 200
    body = view_res.json()
    pub_issue_payload = next(item for item in body["issues"] if item["id"] == pub_issue.id)
    expected_issue_img_url = f"/api/share/{token}/issue-images/{pub_issue_img.id}"
    expected_comment_img_url = f"/api/share/{token}/comment-images/{pub_comment_img.id}"
    assert pub_issue_payload["images"] == [expected_issue_img_url]
    assert len(pub_issue_payload["comments"]) == 1
    assert pub_issue_payload["comments"][0]["images"] == [expected_comment_img_url]

    # Direct /uploads access remains blocked
    assert client.get("/uploads/issue_images/pub_issue.png").status_code == 404
    assert client.get("/uploads/comment_images/pub_comment.png").status_code == 404

    # 2. Unauthenticated guest fetches both images -> 200, exact bytes, security headers
    issue_img_res = client.get(expected_issue_img_url)
    assert issue_img_res.status_code == 200
    assert issue_img_res.content == pub_issue_bytes
    assert issue_img_res.headers.get("cache-control") == "private, no-store"
    assert issue_img_res.headers.get("x-content-type-options") == "nosniff"

    comment_img_res = client.get(expected_comment_img_url)
    assert comment_img_res.status_code == 200
    assert comment_img_res.content == pub_comment_bytes
    assert comment_img_res.headers.get("cache-control") == "private, no-store"
    assert comment_img_res.headers.get("x-content-type-options") == "nosniff"

    # access_count was incremented once by GET /api/share/{token}, NOT by image fetches
    links_res = client.get(
        f"/api/tracks/{track.id}/share-links",
        headers=auth_headers(producer),
    )
    assert links_res.status_code == 200
    assert links_res.json()[0]["access_count"] == 1

    # 3. Hidden issues, internal comment, cross-track, path traversal, and missing IDs -> 404
    assert client.get(f"/api/share/{token}/issue-images/{pending_issue_img.id}").status_code == 404
    assert client.get(f"/api/share/{token}/comment-images/{pending_comment_img.id}").status_code == 404
    assert client.get(f"/api/share/{token}/issue-images/{ir_issue_img.id}").status_code == 404
    assert client.get(f"/api/share/{token}/comment-images/{ir_comment_img.id}").status_code == 404
    assert client.get(f"/api/share/{token}/comment-images/{internal_comment_img.id}").status_code == 404
    assert client.get(f"/api/share/{token}/issue-images/{other_issue_img.id}").status_code == 404
    assert client.get(f"/api/share/{token}/comment-images/{other_comment_img.id}").status_code == 404
    assert client.get(f"/api/share/{token}/issue-images/{traversal_img.id}").status_code == 404
    assert client.get(f"/api/share/{token}/issue-images/999999").status_code == 404
    assert client.get(f"/api/share/{token}/comment-images/999999").status_code == 404
    assert client.get(f"/api/share/unknown-token/issue-images/{pub_issue_img.id}").status_code == 404

    # 4. Expired link -> 410 on both image endpoints
    link_row = db_session.get(TrackShareLink, link_id)
    link_row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    db_session.commit()
    assert client.get(expected_issue_img_url).status_code == 410
    assert client.get(expected_comment_img_url).status_code == 410

    # 5. Revoked link -> 410 on both image endpoints
    created2 = client.post(
        f"/api/tracks/{track.id}/share-links",
        headers=auth_headers(producer),
        json={"expires_in_days": 30, "allow_master": False},
    )
    assert created2.status_code == 201
    link2_id = created2.json()["id"]
    token2 = created2.json()["token"]
    revoke_res = client.delete(
        f"/api/tracks/{track.id}/share-links/{link2_id}",
        headers=auth_headers(producer),
    )
    assert revoke_res.status_code == 200
    assert client.get(f"/api/share/{token2}/issue-images/{pub_issue_img.id}").status_code == 410
    assert client.get(f"/api/share/{token2}/comment-images/{pub_comment_img.id}").status_code == 410
