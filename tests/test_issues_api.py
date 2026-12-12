import json
import sys
from datetime import datetime
from io import BytesIO
from types import SimpleNamespace
from urllib.parse import unquote

import pytest
from sqlalchemy import func, select

from app.models.circle import Circle, CircleMember
from app.models.comment import Comment
from app.models.edit_history import EditHistory
from app.models.issue import Issue, IssueMarker, IssuePhase, IssueStatus, MarkerType, issue_summary
from app.models.issue_audio import IssueAudio
from app.models.notification import Notification
from app.models.stage_assignment import StageAssignment
from app.models.track import TrackStatus
from app.models.track_source_version import TrackSourceVersion
from app.models.workflow_event import WorkflowEvent
from app.security import create_access_token


INTERNAL_VISIBILITY_ERROR = "visibility='internal' is only allowed during multi-review steps."


def _setup_review_track(
    db_session,
    factory,
    *,
    reviewer_count: int,
    required_reviewer_count: int | None = None,
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewers = [factory.user(username=f"reviewer_{index}") for index in range(reviewer_count)]
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter, *reviewers],
    )
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewers[0],
    )
    album.workflow_config = json.dumps(
        {
            "version": 2,
            "steps": [
                {
                    "id": "peer_review",
                    "label": "Peer Review",
                    "type": "review",
                    "ui_variant": "peer_review",
                    "assignee_role": "peer_reviewer",
                    "order": 0,
                    "transitions": {"pass": "__completed"},
                    "assignment_mode": "manual",
                    "required_reviewer_count": required_reviewer_count or reviewer_count,
                },
            ],
        }
    )
    db_session.add_all(
        [
            StageAssignment(
                track_id=track.id,
                stage_id="peer_review",
                user_id=reviewer.id,
                status="pending",
            )
            for reviewer in reviewers
        ]
    )
    db_session.commit()
    return track, submitter, reviewers


def test_create_peer_issue_binds_to_current_source_version(client, db_session, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user()
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )
    latest_version = db_session.scalars(
        select(TrackSourceVersion).where(TrackSourceVersion.track_id == track.id)
    ).first()

    response = client.post(
        f"/api/tracks/{track.id}/issues",
        headers=auth_headers(reviewer),
        json={
            "title": "Clicks at intro",
            "description": "Please clean this up.",
            "phase": "peer",
            "severity": "major",
            "markers": [{"marker_type": "point", "time_start": 1.2}],
        },
    )

    assert response.status_code == 201
    assert response.json()["phase"] == IssuePhase.PEER.value
    assert response.json()["source_version_id"] == latest_version.id
    assert len(response.json()["markers"]) == 1
    assert response.json()["markers"][0]["marker_type"] == "point"
    assert response.json()["markers"][0]["time_start"] == 1.2


def test_create_final_review_issue_binds_to_current_delivery(client, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user()
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter])
    track = factory.track(album=album, submitter=submitter, status=TrackStatus.FINAL_REVIEW)
    delivery = factory.master_delivery(track=track, uploaded_by=mastering, delivery_number=1)

    # The default workflow's ``final_review`` step is assigned to the
    # producer, so only the producer (not the submitter) may raise issues.
    response = client.post(
        f"/api/tracks/{track.id}/issues",
        headers=auth_headers(producer),
        json={
            "title": "Master too bright",
            "description": "The top end feels sharp.",
            "phase": "final_review",
            "severity": "major",
            "markers": [{"marker_type": "point", "time_start": 9.5}],
        },
    )

    assert response.status_code == 201
    assert response.json()["master_delivery_id"] == delivery.id


def test_create_general_issue_no_markers(client, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user()
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )

    response = client.post(
        f"/api/tracks/{track.id}/issues",
        headers=auth_headers(reviewer),
        json={
            "title": "Overall mix too bright",
            "description": "The whole track feels harsh.",
            "phase": "peer",
            "severity": "major",
            "markers": [],
        },
    )

    assert response.status_code == 201
    assert response.json()["markers"] == []


@pytest.mark.parametrize(
    ("track_status", "phase"),
    [
        ("producer_gate", "producer"),
        (TrackStatus.FINAL_REVIEW, "final_review"),
    ],
)
def test_create_approval_issue_rejects_internal_before_any_side_effect(
    client,
    db_session,
    factory,
    auth_headers,
    upload_dir,
    track_status,
    phase,
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user()
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter])
    track = factory.track(album=album, submitter=submitter, status=track_status)
    counts_before = (
        db_session.scalar(select(func.count(Issue.id)).where(Issue.track_id == track.id)),
        db_session.scalar(select(func.count(WorkflowEvent.id)).where(WorkflowEvent.track_id == track.id)),
        db_session.scalar(select(func.count(Notification.id)).where(Notification.related_track_id == track.id)),
    )

    response = client.post(
        f"/api/tracks/{track.id}/issues",
        headers=auth_headers(producer),
        data={
            "title": "Internal approval note",
            "description": "Must not be silently published.",
            "phase": phase,
            "severity": "major",
            "visibility": "internal",
            "markers_json": "[]",
        },
        files={"images": ("approval.png", BytesIO(b"pngdata"), "image/png")},
    )

    assert response.status_code == 422
    assert response.json() == {"detail": INTERNAL_VISIBILITY_ERROR}
    assert (
        db_session.scalar(select(func.count(Issue.id)).where(Issue.track_id == track.id)),
        db_session.scalar(select(func.count(WorkflowEvent.id)).where(WorkflowEvent.track_id == track.id)),
        db_session.scalar(select(func.count(Notification.id)).where(Notification.related_track_id == track.id)),
    ) == counts_before
    assert not (upload_dir / "issue_images").exists()


def test_create_single_reviewer_issue_rejects_explicit_internal_json(
    client,
    db_session,
    factory,
    auth_headers,
):
    track, _submitter, reviewers = _setup_review_track(db_session, factory, reviewer_count=1)

    response = client.post(
        f"/api/tracks/{track.id}/issues",
        headers=auth_headers(reviewers[0]),
        json={
            "title": "Reviewer-only note",
            "description": "Single-review issues cannot be internal.",
            "phase": "peer",
            "severity": "major",
            "visibility": "internal",
            "markers": [],
        },
    )

    assert response.status_code == 422
    assert response.json() == {"detail": INTERNAL_VISIBILITY_ERROR}
    assert db_session.scalar(select(func.count(Issue.id)).where(Issue.track_id == track.id)) == 0


def test_create_multi_reviewer_internal_issue_stays_pending_and_hidden(
    client,
    db_session,
    factory,
    auth_headers,
):
    track, submitter, reviewers = _setup_review_track(
        db_session,
        factory,
        reviewer_count=2,
        required_reviewer_count=1,
    )

    response = client.post(
        f"/api/tracks/{track.id}/issues",
        headers=auth_headers(reviewers[0]),
        data={
            "title": "Needs reviewer discussion",
            "description": "Keep this between reviewers for now.",
            "phase": "peer",
            "severity": "major",
            "visibility": "internal",
            "markers_json": "[]",
        },
        files={"images": ("internal.png", BytesIO(b"pngdata"), "image/png")},
    )

    assert response.status_code == 201
    issue_id = response.json()["id"]
    assert response.json()["status"] == IssueStatus.PENDING_DISCUSSION.value
    assert client.get(f"/api/issues/{issue_id}", headers=auth_headers(submitter)).status_code == 404
    submitter_list = client.get(f"/api/tracks/{track.id}/issues", headers=auth_headers(submitter))
    assert submitter_list.status_code == 200
    assert all(issue["id"] != issue_id for issue in submitter_list.json())
    assert db_session.scalar(
        select(func.count(Notification.id)).where(Notification.related_track_id == track.id)
    ) == 0


def test_create_multi_reviewer_public_issue_stays_open_and_visible(
    client,
    db_session,
    factory,
    auth_headers,
):
    track, submitter, reviewers = _setup_review_track(db_session, factory, reviewer_count=2)

    response = client.post(
        f"/api/tracks/{track.id}/issues",
        headers=auth_headers(reviewers[0]),
        data={
            "title": "Public review issue",
            "description": "The submitter should see this immediately.",
            "phase": "peer",
            "severity": "major",
            "visibility": "public",
            "markers_json": "[]",
        },
        files={"images": ("public.png", BytesIO(b"pngdata"), "image/png")},
    )

    assert response.status_code == 201
    issue_id = response.json()["id"]
    assert response.json()["status"] == IssueStatus.OPEN.value
    image = response.json()["images"][0]
    assert image["image_url"].startswith(f"/api/issue-images/{image['id']}/file?revision=")
    assert datetime.fromisoformat(unquote(image["image_url"].split("?revision=", 1)[1])) == datetime.fromisoformat(image["created_at"])
    attachment = client.get(image["image_url"], headers=auth_headers(submitter))
    assert attachment.status_code == 200, attachment.text
    assert attachment.content == b"pngdata"
    assert client.get(f"/api/issues/{issue_id}", headers=auth_headers(submitter)).status_code == 200
    submitter_list = client.get(f"/api/tracks/{track.id}/issues", headers=auth_headers(submitter))
    assert submitter_list.status_code == 200
    assert any(issue["id"] == issue_id for issue in submitter_list.json())
    assert db_session.scalar(
        select(func.count(Notification.id)).where(Notification.related_track_id == track.id)
    ) >= 1


def test_create_multi_marker_issue(client, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user()
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )

    response = client.post(
        f"/api/tracks/{track.id}/issues",
        headers=auth_headers(reviewer),
        json={
            "title": "Clicks in multiple places",
            "description": "Clicks at intro and bridge.",
            "phase": "peer",
            "severity": "major",
            "markers": [
                {"marker_type": "point", "time_start": 1.2},
                {"marker_type": "range", "time_start": 30.0, "time_end": 45.0},
            ],
        },
    )

    assert response.status_code == 201
    assert len(response.json()["markers"]) == 2
    assert response.json()["markers"][0]["marker_type"] == "point"
    assert response.json()["markers"][1]["marker_type"] == "range"
    assert response.json()["markers"][1]["time_end"] == 45.0


def test_create_range_marker_requires_time_end(client, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user()
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )

    response = client.post(
        f"/api/tracks/{track.id}/issues",
        headers=auth_headers(reviewer),
        json={
            "title": "Long problem section",
            "description": "This needs fixing.",
            "phase": "peer",
            "severity": "minor",
            "markers": [{"marker_type": "range", "time_start": 4.0}],
        },
    )

    assert response.status_code == 422


def test_update_issue_enforces_phase_permissions(client, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user()
    reviewer = factory.user(username="reviewer")
    outsider = factory.user(username="outsider")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )
    source_version = track.source_versions[-1]
    issue = factory.issue(
        track=track,
        author=reviewer,
        phase=IssuePhase.PEER,
        source_version_id=source_version.id,
    )

    failure = client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(outsider),
        json={"status": "resolved"},
    )
    success = client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(submitter),
        json={"status": "resolved"},
    )

    assert failure.status_code == 403
    assert success.status_code == 200
    assert success.json()["status"] == IssueStatus.RESOLVED.value


def test_final_review_issue_status_is_managed_by_mastering_engineer_only(client, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user()
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter])
    track = factory.track(album=album, submitter=submitter, status=TrackStatus.FINAL_REVIEW)
    delivery = factory.master_delivery(track=track, uploaded_by=mastering, delivery_number=1)
    issue = factory.issue(
        track=track,
        author=producer,
        phase=IssuePhase.FINAL_REVIEW,
        master_delivery_id=delivery.id,
    )

    metadata_update = client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(producer),
        json={"title": "Updated final review note"},
    )
    forbidden_status_update = client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(producer),
        json={"status": "resolved"},
    )
    allowed_status_update = client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(mastering),
        json={"status": "resolved"},
    )

    assert metadata_update.status_code == 200
    assert metadata_update.json()["title"] == "Updated final review note"
    assert forbidden_status_update.status_code == 403
    assert allowed_status_update.status_code == 200
    assert allowed_status_update.json()["status"] == IssueStatus.RESOLVED.value


def test_add_comment_rejects_invalid_image_type(client, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user()
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )
    issue = factory.issue(track=track, author=reviewer, phase=IssuePhase.PEER, source_version_id=track.source_versions[-1].id)

    response = client.post(
        f"/api/issues/{issue.id}/comments",
        headers=auth_headers(submitter),
        data={"content": "Here is an image"},
        files={"images": ("note.txt", BytesIO(b"hello"), "text/plain")},
    )

    assert response.status_code == 422


def test_add_comment_persists_images(client, db_session, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user()
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )
    issue = factory.issue(track=track, author=reviewer, phase=IssuePhase.PEER, source_version_id=track.source_versions[-1].id)

    response = client.post(
        f"/api/issues/{issue.id}/comments",
        headers=auth_headers(submitter),
        data={"content": "Please see attached"},
        files=[
            ("images", ("shot.png", BytesIO(b"pngdata"), "image/png")),
            ("images", ("shot2.webp", BytesIO(b"webpdata"), "image/webp")),
        ],
    )

    assert response.status_code == 201
    body = response.json()
    assert len(body["images"]) == 2
    for image, expected in zip(body["images"], [b"pngdata", b"webpdata"]):
        assert image["image_url"].startswith(f"/api/comment-images/{image['id']}/file?revision=")
        assert datetime.fromisoformat(unquote(image["image_url"].split("?revision=", 1)[1])) == datetime.fromisoformat(image["created_at"])
        attachment = client.get(image["image_url"], headers=auth_headers(submitter))
        assert attachment.status_code == 200, attachment.text
        assert attachment.content == expected

    comments = db_session.scalars(select(Comment).where(Comment.issue_id == issue.id)).all()
    assert len(comments) == 1
    assert len(comments[0].images) == 2


def test_create_issue_returns_protected_audio_urls_for_local_uploads(client, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user()
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )

    response = client.post(
        f"/api/tracks/{track.id}/issues",
        headers=auth_headers(reviewer),
        data={
            "title": "Clicks in intro",
            "description": "See attached example",
            "phase": "peer",
            "severity": "major",
            "markers_json": "[]",
        },
        files=[("audios", ("issue-note.wav", BytesIO(b"RIFFissue"), "audio/wav"))],
    )

    assert response.status_code == 201
    audios = response.json()["audios"]
    assert len(audios) == 1
    assert audios[0]["audio_url"] == f"/api/issue-audios/{audios[0]['id']}/file"

    download = client.get(
        audios[0]["audio_url"],
        params={"token": create_access_token(reviewer)},
    )

    assert download.status_code == 200
    assert download.content == b"RIFFissue"
    assert download.headers["content-type"].startswith("audio/wav")


def test_create_issue_accepts_m4a_and_wma_audio_types(client, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user()
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )

    # Browsers send these MIME types for .m4a/.wma files; the direct-upload
    # path validates against ALLOWED_AUDIO_TYPES (the extension check alone is
    # not enough, so issue audio for these formats previously 422'd).
    for index, (filename, content_type) in enumerate([
        ("note.m4a", "audio/mp4"),
        ("note-2.m4a", "audio/x-m4a"),
        ("note.wma", "audio/x-ms-wma"),
    ]):
        response = client.post(
            f"/api/tracks/{track.id}/issues",
            headers=auth_headers(reviewer),
            data={
                "title": f"Clicks {index}",
                "description": "See attached example",
                "phase": "peer",
                "severity": "major",
                "markers_json": "[]",
            },
            files=[("audios", (filename, BytesIO(b"audiodata"), content_type))],
        )
        assert response.status_code == 201, (content_type, response.text)
        assert len(response.json()["audios"]) == 1


def test_create_issue_rejects_r2_audio_key_from_another_track(
    client, db_session, factory, auth_headers, monkeypatch
):
    monkeypatch.setattr("app.routers.issues.settings.R2_ENABLED", True)
    monkeypatch.setitem(
        sys.modules,
        "app.services.r2",
        SimpleNamespace(
            object_exists=lambda key: True,
            get_object_size=lambda key: 1024,
            delete_object=lambda key: None,
        ),
    )
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user()
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )
    other_track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )
    issues_before = db_session.scalar(select(func.count(Issue.id)).where(Issue.track_id == track.id))

    # The key belongs to a *different* track's namespace (shared R2 bucket,
    # predictable key layout) — must be rejected to prevent cross-album leaks.
    response = client.post(
        f"/api/tracks/{track.id}/issues",
        headers=auth_headers(reviewer),
        data={
            "title": "Cross-album audio attempt",
            "description": "Must be rejected before any side effect.",
            "phase": "peer",
            "severity": "major",
            "markers_json": "[]",
            "audio_object_keys": f"tracks/{other_track.id}/source/leak.wav",
            "audio_original_filenames": "leak.wav",
        },
    )

    assert response.status_code == 400
    assert "does not match the expected target" in response.json()["detail"]
    after = db_session.scalar(select(func.count(Issue.id)).where(Issue.track_id == track.id))
    assert after == issues_before


def test_create_issue_accepts_r2_audio_key_scoped_to_own_track(
    client, db_session, factory, auth_headers, monkeypatch
):
    monkeypatch.setattr("app.routers.issues.settings.R2_ENABLED", True)
    monkeypatch.setitem(
        sys.modules,
        "app.services.r2",
        SimpleNamespace(
            object_exists=lambda key: True,
            get_object_size=lambda key: 1024,
            delete_object=lambda key: None,
            download_to_temp=lambda key: __import__("pathlib").Path(factory._audio_file(stem="issue-r2", ext=".wav")),
            generate_download_url=lambda key: f"https://download.example.com/{key}?signed=test",
        ),
    )
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user()
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )
    latest_version = db_session.scalars(
        select(TrackSourceVersion).where(TrackSourceVersion.track_id == track.id)
    ).first()

    response = client.post(
        f"/api/tracks/{track.id}/issues",
        headers=auth_headers(reviewer),
        data={
            "title": "R2 audio note",
            "description": "Attached from this track's own namespace.",
            "phase": "peer",
            "severity": "major",
            "markers_json": "[]",
            "audio_object_keys": f"tracks/{track.id}/issues/0/note.wav",
            "audio_original_filenames": "note.wav",
        },
    )

    assert response.status_code == 201
    body = response.json()
    assert body["source_version_id"] == latest_version.id
    stored_audio = db_session.scalars(
        select(IssueAudio).where(IssueAudio.issue_id == body["id"])
    ).one()
    assert stored_audio.storage_backend == "r2"
    assert stored_audio.file_path == f"tracks/{track.id}/issues/0/note.wav"


def test_add_comment_returns_protected_audio_urls_for_local_uploads(client, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user()
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )
    issue = factory.issue(track=track, author=reviewer, phase=IssuePhase.PEER, source_version_id=track.source_versions[-1].id)

    response = client.post(
        f"/api/issues/{issue.id}/comments",
        headers=auth_headers(submitter),
        data={"content": "Attached audio note"},
        files=[("audios", ("comment-note.wav", BytesIO(b"RIFFcomment"), "audio/wav"))],
    )

    assert response.status_code == 201
    audios = response.json()["audios"]
    assert len(audios) == 1
    assert audios[0]["audio_url"] == f"/api/comment-audios/{audios[0]['id']}/file"

    download = client.get(
        audios[0]["audio_url"],
        params={"token": create_access_token(submitter)},
    )

    assert download.status_code == 200
    assert download.content == b"RIFFcomment"
    assert download.headers["content-type"].startswith("audio/wav")


def test_issue_audio_route_redirects_r2_attachments(client, db_session, factory, auth_headers, monkeypatch):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user()
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )
    issue = factory.issue(track=track, author=reviewer, phase=IssuePhase.PEER, source_version_id=track.source_versions[-1].id)
    issue_audio = IssueAudio(
        issue_id=issue.id,
        file_path="issues/1/example.wav",
        storage_backend="r2",
        original_filename="example.wav",
        duration=1.23,
    )
    db_session.add(issue_audio)
    db_session.commit()
    db_session.refresh(issue_audio)

    monkeypatch.setitem(
        sys.modules,
        "app.services.r2",
        SimpleNamespace(generate_download_url=lambda key: f"https://download.example.com/{key}?signed=test"),
    )

    response = client.get(
        f"/api/issue-audios/{issue_audio.id}/file",
        params={"token": create_access_token(reviewer)},
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert response.headers["location"] == "https://download.example.com/issues/1/example.wav?signed=test"
    assert response.headers["cache-control"] == "private, no-store"


def test_list_issues_for_track(client, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user()
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )
    sv = track.source_versions[-1]
    factory.issue(track=track, author=reviewer, phase=IssuePhase.PEER, source_version_id=sv.id)
    factory.issue(track=track, author=reviewer, phase=IssuePhase.PEER, source_version_id=sv.id)

    response = client.get(f"/api/tracks/{track.id}/issues", headers=auth_headers(reviewer))
    assert response.status_code == 200
    assert len(response.json()) == 2


def test_get_issue_detail(client, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user()
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )
    sv = track.source_versions[-1]
    issue = factory.issue(track=track, author=reviewer, phase=IssuePhase.PEER, source_version_id=sv.id)

    response = client.get(f"/api/issues/{issue.id}", headers=auth_headers(reviewer))
    assert response.status_code == 200
    body = response.json()
    assert body["id"] == issue.id
    assert "comments" in body
    assert "markers" in body


def test_get_issue_not_found(client, factory, auth_headers):
    user = factory.user()
    response = client.get("/api/issues/99999", headers=auth_headers(user))
    assert response.status_code == 404


def test_batch_update_issues(client, db_session, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user()
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )
    sv = track.source_versions[-1]
    issue1 = factory.issue(track=track, author=reviewer, phase=IssuePhase.PEER, source_version_id=sv.id)
    issue2 = factory.issue(track=track, author=reviewer, phase=IssuePhase.PEER, source_version_id=sv.id)

    response = client.patch(
        f"/api/tracks/{track.id}/issues/batch",
        headers=auth_headers(submitter),
        json={
            "issue_ids": [issue1.id, issue2.id],
            "status": "resolved",
            "status_note": "All fixed",
        },
    )
    assert response.status_code == 200
    assert len(response.json()) == 2
    assert all(i["status"] == IssueStatus.RESOLVED.value for i in response.json())


def test_batch_update_issues_forbidden_for_outsider(client, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user()
    reviewer = factory.user(username="reviewer")
    outsider = factory.user(username="outsider")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )
    sv = track.source_versions[-1]
    issue = factory.issue(track=track, author=reviewer, phase=IssuePhase.PEER, source_version_id=sv.id)

    response = client.patch(
        f"/api/tracks/{track.id}/issues/batch",
        headers=auth_headers(outsider),
        json={"issue_ids": [issue.id], "status": "resolved"},
    )
    assert response.status_code == 403


def test_create_marker_time_end_must_exceed_time_start(client, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user()
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )

    response = client.post(
        f"/api/tracks/{track.id}/issues",
        headers=auth_headers(reviewer),
        json={
            "title": "Bad range",
            "description": "End before start.",
            "phase": "peer",
            "severity": "minor",
            "markers": [{"marker_type": "range", "time_start": 10.0, "time_end": 5.0}],
        },
    )
    assert response.status_code == 422


def test_add_comment_text_only(client, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user()
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )
    issue = factory.issue(
        track=track, author=reviewer, phase=IssuePhase.PEER,
        source_version_id=track.source_versions[-1].id,
    )

    response = client.post(
        f"/api/issues/{issue.id}/comments",
        headers=auth_headers(submitter),
        data={"content": "Just a text comment"},
    )
    assert response.status_code == 201
    body = response.json()
    assert body["content"] == "Just a text comment"
    assert body["images"] == []


def test_add_comment_notifies_once_with_track_context(client, factory, auth_headers, monkeypatch):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user()
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )
    issue = factory.issue(
        track=track, author=reviewer, phase=IssuePhase.PEER,
        source_version_id=track.source_versions[-1].id,
    )

    calls: list[dict] = []

    def capture_notify(*args, **kwargs):
        calls.append({"args": args, "kwargs": kwargs})

    monkeypatch.setattr("app.routers.issues.notify", capture_notify)

    response = client.post(
        f"/api/issues/{issue.id}/comments",
        headers=auth_headers(submitter),
        data={"content": "Just a text comment"},
    )

    assert response.status_code == 201
    assert len(calls) == 1
    assert calls[0]["args"][2] == "new_comment"
    assert calls[0]["kwargs"]["related_track_id"] == track.id
    assert calls[0]["kwargs"]["related_issue_id"] == issue.id
    assert calls[0]["kwargs"]["webhook_context"] == {
        "actor_id": submitter.id,
        "actor_name": submitter.display_name,
    }


def test_add_public_comment_notifies_submitter_even_when_not_prior_participant(client, factory, auth_headers, monkeypatch):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )
    issue = factory.issue(
        track=track,
        author=reviewer,
        phase=IssuePhase.PEER,
        source_version_id=track.source_versions[-1].id,
    )

    calls: list[dict] = []

    def capture_notify(*args, **kwargs):
        calls.append({"args": args, "kwargs": kwargs})

    monkeypatch.setattr("app.routers.issues.notify", capture_notify)

    response = client.post(
        f"/api/issues/{issue.id}/comments",
        headers=auth_headers(reviewer),
        data={"content": "Please reply on this issue"},
    )

    assert response.status_code == 201
    assert len(calls) == 1
    assert calls[0]["args"][1] == [submitter.id]
    assert calls[0]["args"][2] == "new_comment"
    assert calls[0]["kwargs"]["related_track_id"] == track.id
    assert calls[0]["kwargs"]["related_issue_id"] == issue.id


def test_add_internal_comment_does_not_notify_submitter(client, factory, auth_headers, monkeypatch):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )
    issue = factory.issue(
        track=track,
        author=reviewer,
        phase=IssuePhase.PEER,
        status=IssueStatus.PENDING_DISCUSSION,
        source_version_id=track.source_versions[-1].id,
    )

    calls: list[dict] = []
    monkeypatch.setattr("app.routers.issues.notify", lambda *args, **kwargs: calls.append({"args": args, "kwargs": kwargs}))

    response = client.post(
        f"/api/issues/{issue.id}/comments",
        headers=auth_headers(reviewer),
        data={"content": "Reviewer-only note"},
    )

    assert response.status_code == 201
    assert calls == []


def test_create_issue_custom_review_step_allows_stage_assignment_reviewer(client, db_session, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user()
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(album=album, submitter=submitter, status="submitted", peer_reviewer=None)

    album.workflow_config = json.dumps(
        {
            "version": 2,
            "steps": [
                {
                    "id": "custom_review",
                    "label": "Custom Review",
                    "type": "review",
                    "ui_variant": "generic",
                    "assignee_role": "peer_reviewer",
                    "order": 0,
                    "transitions": {"pass": "final_gate"},
                    "assignment_mode": "manual",
                    "required_reviewer_count": 1,
                },
                {
                    "id": "final_gate",
                    "label": "Final Gate",
                    "type": "approval",
                    "assignee_role": "producer",
                    "order": 1,
                    "transitions": {"approve": "__completed"},
                },
            ],
        }
    )
    track.status = "custom_review"
    db_session.add(
        StageAssignment(
            track_id=track.id,
            stage_id="custom_review",
            user_id=reviewer.id,
            status="pending",
        )
    )
    db_session.commit()

    response = client.post(
        f"/api/tracks/{track.id}/issues",
        headers=auth_headers(reviewer),
        json={
            "title": "Needs tweak",
            "description": "Custom review note",
            "phase": "custom_review",
            "severity": "major",
            "markers": [],
        },
    )

    assert response.status_code == 201
    assert response.json()["phase"] == "custom_review"


def test_create_issue_custom_review_step_rejects_unassigned_member(client, db_session, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user()
    reviewer = factory.user(username="reviewer")
    outsider = factory.user(username="outsider")
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter, reviewer, outsider],
    )
    track = factory.track(album=album, submitter=submitter, status="submitted", peer_reviewer=None)

    album.workflow_config = json.dumps(
        {
            "version": 2,
            "steps": [
                {
                    "id": "custom_review",
                    "label": "Custom Review",
                    "type": "review",
                    "ui_variant": "generic",
                    "assignee_role": "peer_reviewer",
                    "order": 0,
                    "transitions": {"pass": "final_gate"},
                    "assignment_mode": "manual",
                    "required_reviewer_count": 1,
                },
                {
                    "id": "final_gate",
                    "label": "Final Gate",
                    "type": "approval",
                    "assignee_role": "producer",
                    "order": 1,
                    "transitions": {"approve": "__completed"},
                },
            ],
        }
    )
    track.status = "custom_review"
    db_session.add(
        StageAssignment(
            track_id=track.id,
            stage_id="custom_review",
            user_id=reviewer.id,
            status="pending",
        )
    )
    db_session.commit()

    response = client.post(
        f"/api/tracks/{track.id}/issues",
        headers=auth_headers(outsider),
        json={
            "title": "Unauthorized note",
            "description": "Should fail",
            "phase": "custom_review",
            "severity": "major",
            "markers": [],
        },
    )

    assert response.status_code == 403


def test_multi_reviewer_issue_defaults_to_pending_discussion_and_hidden_from_submitter(client, db_session, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer_a = factory.user(username="reviewer_a")
    reviewer_b = factory.user(username="reviewer_b")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer_a, reviewer_b])
    track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=reviewer_a)

    db_session.add_all([
        StageAssignment(track_id=track.id, stage_id="peer_review", user_id=reviewer_a.id, status="pending"),
        StageAssignment(track_id=track.id, stage_id="peer_review", user_id=reviewer_b.id, status="pending"),
    ])
    album.workflow_config = json.dumps(
        {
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
                    "assignee_role": "producer",
                    "order": 2,
                    "transitions": {"approve": "__completed"},
                },
            ],
        }
    )
    db_session.commit()

    create_response = client.post(
        f"/api/tracks/{track.id}/issues",
        headers=auth_headers(reviewer_a),
        json={
            "title": "Needs discussion",
            "description": "Reviewer notes",
            "phase": "peer",
            "severity": "major",
            "markers": [],
        },
    )

    assert create_response.status_code == 201
    issue_id = create_response.json()["id"]
    assert create_response.json()["status"] == IssueStatus.PENDING_DISCUSSION.value

    list_submitter = client.get(f"/api/tracks/{track.id}/issues", headers=auth_headers(submitter))
    assert list_submitter.status_code == 200
    assert all(item["id"] != issue_id for item in list_submitter.json())

    detail_submitter = client.get(f"/api/issues/{issue_id}", headers=auth_headers(submitter))
    assert detail_submitter.status_code == 404

    track_detail_submitter = client.get(f"/api/tracks/{track.id}", headers=auth_headers(submitter))
    assert track_detail_submitter.status_code == 200
    assert track_detail_submitter.json()["track"]["open_issue_count"] == 0


def test_pending_discussion_visible_after_reviewer_moves_to_open(client, db_session, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=reviewer)
    issue = factory.issue(
        track=track,
        author=reviewer,
        phase=IssuePhase.PEER,
        status=IssueStatus.PENDING_DISCUSSION,
        source_version_id=track.source_versions[-1].id,
    )

    hidden_detail = client.get(f"/api/issues/{issue.id}", headers=auth_headers(submitter))
    assert hidden_detail.status_code == 404

    update_response = client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(reviewer),
        json={"status": "open"},
    )
    assert update_response.status_code == 200
    assert update_response.json()["status"] == IssueStatus.OPEN.value

    visible_detail = client.get(f"/api/issues/{issue.id}", headers=auth_headers(submitter))
    assert visible_detail.status_code == 200


def test_non_author_reviewer_can_publish_pending_discussion_issue(client, db_session, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer_a = factory.user(username="reviewer_a")
    reviewer_b = factory.user(username="reviewer_b")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer_a, reviewer_b])
    track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=reviewer_a)

    db_session.add_all([
        StageAssignment(track_id=track.id, stage_id="peer_review", user_id=reviewer_a.id, status="pending"),
        StageAssignment(track_id=track.id, stage_id="peer_review", user_id=reviewer_b.id, status="pending"),
    ])
    album.workflow_config = json.dumps(
        {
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
                    "assignee_role": "producer",
                    "order": 2,
                    "transitions": {"approve": "__completed"},
                },
            ],
        }
    )
    db_session.commit()

    issue = factory.issue(
        track=track,
        author=reviewer_a,
        phase=IssuePhase.PEER,
        status=IssueStatus.PENDING_DISCUSSION,
        source_version_id=track.source_versions[-1].id,
    )

    publish = client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(reviewer_b),
        json={"status": "open"},
    )

    assert publish.status_code == 200
    assert publish.json()["status"] == IssueStatus.OPEN.value

    visible_detail = client.get(f"/api/issues/{issue.id}", headers=auth_headers(submitter))
    assert visible_detail.status_code == 200

    visible_list = client.get(f"/api/tracks/{track.id}/issues", headers=auth_headers(submitter))
    assert visible_list.status_code == 200
    assert any(item["id"] == issue.id for item in visible_list.json())


def test_submitter_cannot_change_pending_discussion_status(client, db_session, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=reviewer)
    issue = factory.issue(
        track=track,
        author=reviewer,
        phase=IssuePhase.PEER,
        status=IssueStatus.PENDING_DISCUSSION,
        source_version_id=track.source_versions[-1].id,
    )

    response = client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(submitter),
        json={"status": "resolved"},
    )

    assert response.status_code == 404


def test_reviewer_can_mark_pending_discussion_internal_resolved_and_keep_hidden(client, db_session, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=reviewer)
    issue = factory.issue(
        track=track,
        author=reviewer,
        phase=IssuePhase.PEER,
        status=IssueStatus.PENDING_DISCUSSION,
        source_version_id=track.source_versions[-1].id,
    )

    to_internal_resolved = client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(reviewer),
        json={"status": "internal_resolved"},
    )
    assert to_internal_resolved.status_code == 200
    assert to_internal_resolved.json()["status"] == "internal_resolved"

    list_for_submitter = client.get(f"/api/tracks/{track.id}/issues", headers=auth_headers(submitter))
    assert list_for_submitter.status_code == 200
    assert all(item["id"] != issue.id for item in list_for_submitter.json())

    detail_for_submitter = client.get(f"/api/issues/{issue.id}", headers=auth_headers(submitter))
    assert detail_for_submitter.status_code == 404


def test_internal_resolved_becomes_visible_when_published_open(client, db_session, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=reviewer)
    issue = factory.issue(
        track=track,
        author=reviewer,
        phase=IssuePhase.PEER,
        status=IssueStatus.INTERNAL_RESOLVED,
        source_version_id=track.source_versions[-1].id,
    )

    hidden_detail = client.get(f"/api/issues/{issue.id}", headers=auth_headers(submitter))
    assert hidden_detail.status_code == 404

    publish = client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(reviewer),
        json={"status": "open"},
    )
    assert publish.status_code == 200
    assert publish.json()["status"] == IssueStatus.OPEN.value

    visible_detail = client.get(f"/api/issues/{issue.id}", headers=auth_headers(submitter))
    assert visible_detail.status_code == 200


def test_non_author_reviewer_can_publish_internal_resolved_issue(client, db_session, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer_a = factory.user(username="reviewer_a")
    reviewer_b = factory.user(username="reviewer_b")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer_a, reviewer_b])
    track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=reviewer_a)

    db_session.add_all([
        StageAssignment(track_id=track.id, stage_id="peer_review", user_id=reviewer_a.id, status="pending"),
        StageAssignment(track_id=track.id, stage_id="peer_review", user_id=reviewer_b.id, status="pending"),
    ])
    album.workflow_config = json.dumps(
        {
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
                    "assignee_role": "producer",
                    "order": 2,
                    "transitions": {"approve": "__completed"},
                },
            ],
        }
    )
    db_session.commit()

    issue = factory.issue(
        track=track,
        author=reviewer_a,
        phase=IssuePhase.PEER,
        status=IssueStatus.INTERNAL_RESOLVED,
        source_version_id=track.source_versions[-1].id,
    )

    publish = client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(reviewer_b),
        json={"status": "open"},
    )

    assert publish.status_code == 200
    assert publish.json()["status"] == IssueStatus.OPEN.value

    visible_detail = client.get(f"/api/issues/{issue.id}", headers=auth_headers(submitter))
    assert visible_detail.status_code == 200

    visible_list = client.get(f"/api/tracks/{track.id}/issues", headers=auth_headers(submitter))
    assert visible_list.status_code == 200
    assert any(item["id"] == issue.id for item in visible_list.json())


def test_internal_resolved_not_counted_as_open_issue_for_submitter(client, db_session, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=reviewer)

    factory.issue(
        track=track,
        author=reviewer,
        phase=IssuePhase.PEER,
        status=IssueStatus.INTERNAL_RESOLVED,
        source_version_id=track.source_versions[-1].id,
    )

    detail = client.get(f"/api/tracks/{track.id}", headers=auth_headers(submitter))
    assert detail.status_code == 200
    assert detail.json()["track"]["open_issue_count"] == 0


def test_single_reviewer_issue_stays_open_by_default(client, db_session, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=reviewer)

    db_session.add(StageAssignment(track_id=track.id, stage_id="peer_review", user_id=reviewer.id, status="pending"))
    album.workflow_config = json.dumps(
        {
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
                    "required_reviewer_count": 1,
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
                    "assignee_role": "producer",
                    "order": 2,
                    "transitions": {"approve": "__completed"},
                },
            ],
        }
    )
    db_session.commit()

    create_response = client.post(
        f"/api/tracks/{track.id}/issues",
        headers=auth_headers(reviewer),
        json={
            "title": "Directly visible",
            "description": "Single-review issue",
            "phase": "peer",
            "severity": "major",
            "markers": [],
        },
    )

    assert create_response.status_code == 201
    assert create_response.json()["status"] == IssueStatus.OPEN.value


def test_submitter_cannot_see_internal_comments_after_issue_is_published(client, db_session, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=reviewer)

    issue = factory.issue(
        track=track,
        author=reviewer,
        phase=IssuePhase.PEER,
        status=IssueStatus.PENDING_DISCUSSION,
        source_version_id=track.source_versions[-1].id,
    )

    first_comment = client.post(
        f"/api/issues/{issue.id}/comments",
        headers=auth_headers(reviewer),
        data={"content": "Internal note"},
    )
    assert first_comment.status_code == 201
    assert first_comment.json()["visibility"] == "internal"

    publish = client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(reviewer),
        json={"status": "open"},
    )
    assert publish.status_code == 200

    second_comment = client.post(
        f"/api/issues/{issue.id}/comments",
        headers=auth_headers(reviewer),
        data={"content": "Public note"},
    )
    assert second_comment.status_code == 201
    assert second_comment.json()["visibility"] == "public"

    detail_for_submitter = client.get(f"/api/issues/{issue.id}", headers=auth_headers(submitter))
    assert detail_for_submitter.status_code == 200
    comment_payload = detail_for_submitter.json()["comments"]
    assert len(comment_payload) == 1
    assert comment_payload[0]["content"] == "Public note"
    assert comment_payload[0]["visibility"] == "public"


# ── Phase 0: Optional issue title, issue_summary, and PATCH markers ──────────


def test_issue_summary_helper_prefers_title_and_falls_back_to_description():
    titled = SimpleNamespace(title="  Legacy vocal clash  ", description="Body line 1\nBody line 2")
    assert issue_summary(titled) == "Legacy vocal clash"

    multiline = SimpleNamespace(title="   ", description="\n\n  Intro clicks at 0:12  \nSecond line")
    assert issue_summary(multiline) == "Intro clicks at 0:12"

    exact_40 = "a" * 40
    assert issue_summary(SimpleNamespace(title="", description=exact_40), max_len=40) == exact_40

    over_40 = "This description line is definitely much longer than forty characters in total"
    truncated = issue_summary(SimpleNamespace(title="", description=over_40), max_len=40)
    assert len(truncated) <= 40
    assert truncated.endswith("…")
    assert not truncated[:-1].endswith(" ")

    assert issue_summary(SimpleNamespace(title=None, description="  \n  ")) == ""


def test_create_issue_without_title_json_and_multipart(client, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )

    for json_payload in [
        {"description": "Omitted title in JSON", "severity": "major"},
        {"title": None, "description": "Null title in JSON", "severity": "minor"},
        {"title": "   ", "description": "Whitespace title in JSON", "severity": "suggestion"},
    ]:
        resp = client.post(
            f"/api/tracks/{track.id}/issues",
            headers=auth_headers(reviewer),
            json=json_payload,
        )
        assert resp.status_code == 201, resp.text
        assert resp.json()["title"] == ""
        assert resp.json()["description"] == json_payload["description"]

    for form_payload in [
        {"description": "Omitted title in multipart", "severity": "major", "markers_json": "[]"},
        {"title": "", "description": "Empty title in multipart", "severity": "major", "markers_json": "[]"},
        {"title": "   ", "description": "Blank title in multipart", "severity": "major", "markers_json": "[]"},
    ]:
        resp = client.post(
            f"/api/tracks/{track.id}/issues",
            headers=auth_headers(reviewer),
            data=form_payload,
        )
        assert resp.status_code == 201, resp.text
        assert resp.json()["title"] == ""
        assert resp.json()["description"] == form_payload["description"]

    # Listing and detail retrieval cleanly serialize empty title
    listed = client.get(f"/api/tracks/{track.id}/issues", headers=auth_headers(reviewer))
    assert listed.status_code == 200
    assert len(listed.json()) == 6
    assert all(item["title"] == "" for item in listed.json())

    detail = client.get(f"/api/issues/{listed.json()[0]['id']}", headers=auth_headers(reviewer))
    assert detail.status_code == 200
    assert detail.json()["title"] == ""

    # Description is still required (and title max_length=200 still enforced)
    assert client.post(
        f"/api/tracks/{track.id}/issues",
        headers=auth_headers(reviewer),
        json={"description": "   "},
    ).status_code == 422
    assert client.post(
        f"/api/tracks/{track.id}/issues",
        headers=auth_headers(reviewer),
        json={"title": "x" * 201, "description": "Too long title"},
    ).status_code == 422
    assert client.post(
        f"/api/tracks/{track.id}/issues",
        headers=auth_headers(reviewer),
        data={"title": "", "description": "   "},
    ).status_code == 422
    assert client.post(
        f"/api/tracks/{track.id}/issues",
        headers=auth_headers(reviewer),
        data={"title": "x" * 201, "description": "Too long title"},
    ).status_code == 422


def test_untitled_issue_uses_description_summary_in_notifications_mentions_and_events(
    client, db_session, factory, auth_headers
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )

    long_first_line = "副歌进入前的鼓组过门高频过刺并且左右声道相位略有偏移需要重新调整一下均衡器和压缩器的阈值参数"
    assert len(long_first_line) > 40
    description = f"\n  {long_first_line}\nSecond line mentioning @user:{producer.id}"
    expected_summary = issue_summary(SimpleNamespace(title="", description=description))
    assert len(expected_summary) <= 40
    assert expected_summary.endswith("…")

    create_resp = client.post(
        f"/api/tracks/{track.id}/issues",
        headers=auth_headers(reviewer),
        json={"description": description, "severity": "major"},
    )
    assert create_resp.status_code == 201
    issue_id = create_resp.json()["id"]
    assert create_resp.json()["title"] == ""

    new_issue_notifs = db_session.scalars(
        select(Notification).where(
            Notification.user_id == submitter.id,
            Notification.type == "new_issue",
            Notification.related_issue_id == issue_id,
        )
    ).all()
    assert len(new_issue_notifs) == 1
    assert new_issue_notifs[0].title == f"新问题：{expected_summary}"

    mention_notifs = db_session.scalars(
        select(Notification).where(
            Notification.user_id == producer.id,
            Notification.type == "user_mentioned",
            Notification.related_issue_id == issue_id,
        )
    ).all()
    assert len(mention_notifs) == 1
    assert expected_summary in mention_notifs[0].body

    created_event = db_session.scalars(
        select(WorkflowEvent).where(
            WorkflowEvent.track_id == track.id,
            WorkflowEvent.event_type == "issue_created",
        )
    ).one()
    assert json.loads(created_event.payload)["title"] == expected_summary

    comment_resp = client.post(
        f"/api/issues/{issue_id}/comments",
        headers=auth_headers(submitter),
        data={"content": f"Noted, looping @user:{producer.id}"},
    )
    assert comment_resp.status_code == 201
    comment_notif = db_session.scalars(
        select(Notification).where(
            Notification.user_id == reviewer.id,
            Notification.type == "new_comment",
            Notification.related_issue_id == issue_id,
        )
    ).one()
    assert expected_summary in comment_notif.body

    resolve_resp = client.patch(
        f"/api/issues/{issue_id}",
        headers=auth_headers(submitter),
        json={"status": "resolved", "status_note": f"Fixed, cc @user:{producer.id}"},
    )
    assert resolve_resp.status_code == 200
    status_notif = db_session.scalars(
        select(Notification).where(
            Notification.user_id == reviewer.id,
            Notification.type == "issue_status_changed",
            Notification.related_issue_id == issue_id,
        )
    ).one()
    assert status_notif.body == f"「{expected_summary}」被标记为 resolved"


def test_legacy_titled_issue_preserves_title_and_allows_clearing_via_patch(
    client, db_session, factory, auth_headers
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )

    create_resp = client.post(
        f"/api/tracks/{track.id}/issues",
        headers=auth_headers(reviewer),
        json={
            "title": "  Legacy vocal clash  ",
            "description": "Original body line",
            "severity": "major",
        },
    )
    assert create_resp.status_code == 201
    issue_id = create_resp.json()["id"]
    assert create_resp.json()["title"] == "Legacy vocal clash"

    new_notif = db_session.scalars(
        select(Notification).where(
            Notification.user_id == submitter.id,
            Notification.type == "new_issue",
            Notification.related_issue_id == issue_id,
        )
    ).one()
    assert new_notif.title == "新问题：Legacy vocal clash"

    # Editing description without passing title preserves legacy title
    edit_desc = client.patch(
        f"/api/issues/{issue_id}",
        headers=auth_headers(reviewer),
        json={"description": "Updated body line"},
    )
    assert edit_desc.status_code == 200
    assert edit_desc.json()["title"] == "Legacy vocal clash"
    assert edit_desc.json()["description"] == "Updated body line"

    # Clearing title via whitespace normalizes to "" and logs summary fallback in event
    clear_title = client.patch(
        f"/api/issues/{issue_id}",
        headers=auth_headers(reviewer),
        json={"title": "   "},
    )
    assert clear_title.status_code == 200
    assert clear_title.json()["title"] == ""

    latest_event = db_session.scalars(
        select(WorkflowEvent)
        .where(WorkflowEvent.track_id == track.id, WorkflowEvent.event_type == "issue_updated")
        .order_by(WorkflowEvent.id.desc())
    ).first()
    assert json.loads(latest_event.payload)["title"] == "Updated body line"

    # Re-setting and clearing via null and multipart form without title
    assert client.patch(
        f"/api/issues/{issue_id}",
        headers=auth_headers(reviewer),
        json={"title": "Temporary title"},
    ).json()["title"] == "Temporary title"
    assert client.patch(
        f"/api/issues/{issue_id}",
        headers=auth_headers(reviewer),
        json={"title": None},
    ).json()["title"] == ""

    form_edit = client.patch(
        f"/api/issues/{issue_id}",
        headers=auth_headers(reviewer),
        data={"description": "Form updated description"},
    )
    assert form_edit.status_code == 200
    assert form_edit.json()["title"] == ""
    assert form_edit.json()["description"] == "Form updated description"

    # Reject empty description on PATCH (JSON and multipart)
    assert client.patch(
        f"/api/issues/{issue_id}",
        headers=auth_headers(reviewer),
        json={"description": "   "},
    ).status_code == 422
    assert client.patch(
        f"/api/issues/{issue_id}",
        headers=auth_headers(reviewer),
        data={"description": "   "},
    ).status_code == 422


def test_patch_issue_replaces_markers_json_and_multipart_with_history_and_ws(
    client, db_session, factory, auth_headers, monkeypatch
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )
    issue = factory.issue(
        track=track,
        author=reviewer,
        phase=IssuePhase.PEER,
        source_version_id=track.source_versions[-1].id,
    )
    old_marker_ids = [m.id for m in issue.markers]
    assert len(old_marker_ids) == 1

    ws_messages: list[tuple[int, dict]] = []

    async def capture_broadcast(track_id: int, message: dict) -> None:
        ws_messages.append((track_id, message))

    monkeypatch.setattr("app.realtime.track_manager.broadcast", capture_broadcast)

    # JSON PATCH replacing with mixed point (stray time_end normalized to None) + range
    json_resp = client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(reviewer),
        json={
            "markers": [
                {"marker_type": "point", "time_start": 2.5, "time_end": 9.9},
                {"marker_type": "range", "time_start": 10.0, "time_end": 25.5},
            ],
        },
    )
    assert json_resp.status_code == 200, json_resp.text
    markers = json_resp.json()["markers"]
    assert len(markers) == 2
    assert markers[0]["marker_type"] == "point"
    assert markers[0]["time_start"] == 2.5
    assert markers[0]["time_end"] is None
    assert markers[1]["marker_type"] == "range"
    assert markers[1]["time_start"] == 10.0
    assert markers[1]["time_end"] == 25.5

    db_session.expire_all()
    db_markers = db_session.scalars(
        select(IssueMarker).where(IssueMarker.issue_id == issue.id).order_by(IssueMarker.id)
    ).all()
    assert [(m.marker_type, m.time_start, m.time_end) for m in db_markers] == [
        (MarkerType.POINT, 2.5, None),
        (MarkerType.RANGE, 10.0, 25.5),
    ]

    histories = db_session.scalars(
        select(EditHistory)
        .where(EditHistory.entity_type == "issue", EditHistory.entity_id == issue.id)
        .order_by(EditHistory.id)
    ).all()
    assert len(histories) == 1
    assert histories[0].edited_by_id == reviewer.id
    old_payload = json.loads(histories[0].old_content)
    assert old_payload["markers"] == [{"marker_type": "point", "time_start": 12.3, "time_end": None}]
    assert old_payload["summary"] == issue.title

    assert len(ws_messages) == 1
    assert ws_messages[0][0] == track.id
    assert ws_messages[0][1]["type"] == "track_updated"
    assert ws_messages[0][1]["issue_id"] == issue.id
    assert ws_messages[0][1]["markers"] == markers

    # Multipart PATCH replacing markers via markers_json
    ws_messages.clear()
    form_resp = client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(reviewer),
        data={
            "markers_json": json.dumps([
                {"marker_type": "range", "time_start": 1.0, "time_end": 4.5},
                {"marker_type": "point", "time_start": 8.0},
            ]),
        },
    )
    assert form_resp.status_code == 200, form_resp.text
    form_markers = form_resp.json()["markers"]
    assert [(m["marker_type"], m["time_start"], m["time_end"]) for m in form_markers] == [
        ("range", 1.0, 4.5),
        ("point", 8.0, None),
    ]
    assert len(ws_messages) == 1
    assert ws_messages[0][1]["markers"] == form_markers

    db_session.expire_all()
    histories = db_session.scalars(
        select(EditHistory)
        .where(EditHistory.entity_type == "issue", EditHistory.entity_id == issue.id)
        .order_by(EditHistory.id)
    ).all()
    assert len(histories) == 2
    assert json.loads(histories[1].old_content)["markers"] == [
        {"marker_type": "point", "time_start": 2.5, "time_end": None},
        {"marker_type": "range", "time_start": 10.0, "time_end": 25.5},
    ]


def test_patch_issue_clears_markers_json_and_multipart(client, db_session, factory, auth_headers, monkeypatch):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )
    issue = factory.issue(
        track=track,
        author=reviewer,
        phase=IssuePhase.PEER,
        source_version_id=track.source_versions[-1].id,
    )

    ws_messages: list[dict] = []

    async def capture_broadcast(_track_id: int, message: dict) -> None:
        ws_messages.append(message)

    monkeypatch.setattr("app.realtime.track_manager.broadcast", capture_broadcast)

    clear_json = client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(reviewer),
        json={"markers": []},
    )
    assert clear_json.status_code == 200
    assert clear_json.json()["markers"] == []
    assert db_session.scalars(select(IssueMarker).where(IssueMarker.issue_id == issue.id)).all() == []
    assert ws_messages[-1]["markers"] == []

    # Re-add a marker and clear via multipart markers_json="[]"
    assert client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(reviewer),
        json={"markers": [{"marker_type": "point", "time_start": 5.0}]},
    ).status_code == 200

    clear_form = client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(reviewer),
        data={"markers_json": "[]"},
    )
    assert clear_form.status_code == 200
    assert clear_form.json()["markers"] == []
    assert db_session.scalars(select(IssueMarker).where(IssueMarker.issue_id == issue.id)).all() == []


def test_patch_issue_omitting_or_null_markers_preserves_existing(client, db_session, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )
    issue = factory.issue(
        track=track,
        author=reviewer,
        phase=IssuePhase.PEER,
        source_version_id=track.source_versions[-1].id,
        marker_type=MarkerType.RANGE,
    )
    original_marker_id = issue.markers[0].id

    for method_kwargs in [
        {"json": {"description": "Edit without markers key"}},
        {"json": {"markers": None, "severity": "minor"}},
        {"data": {"description": "Form edit without markers_json"}},
    ]:
        resp = client.patch(
            f"/api/issues/{issue.id}",
            headers=auth_headers(reviewer),
            **method_kwargs,
        )
        assert resp.status_code == 200, resp.text
        assert len(resp.json()["markers"]) == 1
        assert resp.json()["markers"][0]["id"] == original_marker_id
        assert resp.json()["markers"][0]["marker_type"] == "range"
        assert resp.json()["markers"][0]["time_start"] == 12.3
        assert resp.json()["markers"][0]["time_end"] == 18.0

    histories = db_session.scalars(
        select(EditHistory).where(EditHistory.entity_type == "issue", EditHistory.entity_id == issue.id)
    ).all()
    assert all("markers" not in json.loads(h.old_content) for h in histories)


def test_patch_and_post_reject_invalid_markers_without_mutating_existing(client, db_session, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer = factory.user(username="reviewer")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )

    # POST normalizes point marker's time_end to None
    post_point = client.post(
        f"/api/tracks/{track.id}/issues",
        headers=auth_headers(reviewer),
        json={
            "description": "Point marker normalization check",
            "markers": [{"marker_type": "point", "time_start": 3.0, "time_end": 7.0}],
        },
    )
    assert post_point.status_code == 201
    assert post_point.json()["markers"][0]["time_end"] is None

    # POST rejects invalid ranges and negative time_start
    for bad_marker in [
        {"marker_type": "range", "time_start": 5.0},
        {"marker_type": "range", "time_start": 5.0, "time_end": 5.0},
        {"marker_type": "range", "time_start": 5.0, "time_end": 2.0},
        {"marker_type": "point", "time_start": -1.0},
    ]:
        assert client.post(
            f"/api/tracks/{track.id}/issues",
            headers=auth_headers(reviewer),
            json={"description": "Bad marker", "markers": [bad_marker]},
        ).status_code == 422

    issue = factory.issue(
        track=track,
        author=reviewer,
        phase=IssuePhase.PEER,
        source_version_id=track.source_versions[-1].id,
    )
    original_marker_id = issue.markers[0].id

    # PATCH JSON rejections
    for bad_marker in [
        {"marker_type": "range", "time_start": 5.0},
        {"marker_type": "range", "time_start": 5.0, "time_end": 5.0},
        {"marker_type": "range", "time_start": 10.0, "time_end": 4.0},
        {"marker_type": "point", "time_start": -0.5},
    ]:
        resp = client.patch(
            f"/api/issues/{issue.id}",
            headers=auth_headers(reviewer),
            json={"markers": [bad_marker]},
        )
        assert resp.status_code == 422

    # PATCH multipart rejections
    for bad_markers_json in [
        "{not-json",
        '{"marker_type": "point", "time_start": 1.0}',
        json.dumps([{"marker_type": "range", "time_start": 8.0, "time_end": 2.0}]),
    ]:
        resp = client.patch(
            f"/api/issues/{issue.id}",
            headers=auth_headers(reviewer),
            data={"markers_json": bad_markers_json},
        )
        assert resp.status_code == 422

    db_session.expire_all()
    remaining = db_session.scalars(select(IssueMarker).where(IssueMarker.issue_id == issue.id)).all()
    assert [m.id for m in remaining] == [original_marker_id]
    assert db_session.scalars(
        select(EditHistory).where(EditHistory.entity_type == "issue", EditHistory.entity_id == issue.id)
    ).all() == []


def test_patch_issue_rejects_unauthorized_marker_edit(client, db_session, factory, auth_headers):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer = factory.user(username="reviewer")
    outsider = factory.user(username="outsider")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )
    issue = factory.issue(
        track=track,
        author=reviewer,
        phase=IssuePhase.PEER,
        source_version_id=track.source_versions[-1].id,
    )
    original_marker_id = issue.markers[0].id

    # Outsider cannot edit markers
    outsider_resp = client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(outsider),
        json={"markers": [{"marker_type": "point", "time_start": 1.0}]},
    )
    assert outsider_resp.status_code == 403

    # Submitter (composer) cannot edit reviewer's markers or wipe them
    submitter_resp = client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(submitter),
        json={"markers": []},
    )
    assert submitter_resp.status_code == 403

    submitter_form_resp = client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(submitter),
        data={"markers_json": "[]"},
    )
    assert submitter_form_resp.status_code == 403

    db_session.expire_all()
    remaining = db_session.scalars(select(IssueMarker).where(IssueMarker.issue_id == issue.id)).all()
    assert [m.id for m in remaining] == [original_marker_id]

    # Submitter can still update status normally
    resolve_resp = client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(submitter),
        json={"status": "resolved"},
    )
    assert resolve_resp.status_code == 200
    assert resolve_resp.json()["status"] == IssueStatus.RESOLVED.value

    # Unassigned producer on a peer_review issue cannot overwrite peer markers
    unassigned_producer_resp = client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(producer),
        json={"markers": [{"marker_type": "range", "time_start": 4.0, "time_end": 9.0}]},
    )
    assert unassigned_producer_resp.status_code == 403

    # Issue author (reviewer) is allowed to edit markers
    reviewer_resp = client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(reviewer),
        json={"markers": [{"marker_type": "range", "time_start": 4.0, "time_end": 9.0}]},
    )
    assert reviewer_resp.status_code == 200
    assert len(reviewer_resp.json()["markers"]) == 1
    assert reviewer_resp.json()["markers"][0]["marker_type"] == "range"


def test_patch_hidden_issue_markers_omits_marker_payload_from_track_ws_broadcast(
    client, db_session, factory, auth_headers, monkeypatch
):
    track, _submitter, reviewers = _setup_review_track(db_session, factory, reviewer_count=2)
    issue = factory.issue(
        track=track,
        author=reviewers[0],
        phase=IssuePhase.PEER,
        status=IssueStatus.PENDING_DISCUSSION,
        source_version_id=track.source_versions[-1].id,
    )

    ws_messages: list[dict] = []

    async def capture_broadcast(_track_id: int, message: dict) -> None:
        ws_messages.append(message)

    monkeypatch.setattr("app.realtime.track_manager.broadcast", capture_broadcast)

    resp = client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(reviewers[0]),
        json={"markers": [{"marker_type": "point", "time_start": 6.0}]},
    )
    assert resp.status_code == 200
    assert len(resp.json()["markers"]) == 1
    assert len(ws_messages) == 1
    assert ws_messages[0] == {"type": "track_updated", "track_id": track.id}


# ── P1 #4: Phase-bound issue authorization across step transitions ───────────


def test_composer_cannot_edit_producer_issue_during_producer_revision_while_co_producer_can(
    client, db_session, factory, auth_headers
):
    producer = factory.user(role="producer", username="producer_p4")
    co_producer = factory.user(username="co_producer_p4")
    mastering = factory.user(role="mastering_engineer", username="mastering_p4")
    submitter = factory.user(username="submitter_p4")

    circle = Circle(name="P4 Circle", created_by=producer.id)
    db_session.add(circle)
    db_session.flush()
    db_session.add_all([
        CircleMember(circle_id=circle.id, user_id=producer.id, role="owner"),
        CircleMember(circle_id=circle.id, user_id=co_producer.id, role="co_producer"),
        CircleMember(circle_id=circle.id, user_id=submitter.id, role="member"),
    ])
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter, co_producer],
    )
    album.circle_id = circle.id
    db_session.commit()

    track = factory.track(
        album=album,
        submitter=submitter,
        status="producer_revision",
    )
    issue = factory.issue(
        track=track,
        author=producer,
        phase=IssuePhase.PRODUCER,
        source_version_id=track.source_versions[-1].id,
    )
    original_description = issue.description
    original_marker_ids = [m.id for m in issue.markers]

    # Composer must NOT overwrite producer's issue content or wipe markers during producer_revision.
    assert client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(submitter),
        json={"description": "Tampered by composer"},
    ).status_code == 403
    assert client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(submitter),
        json={"markers": []},
    ).status_code == 403

    db_session.expire_all()
    db_issue = db_session.get(Issue, issue.id)
    assert db_issue.description == original_description
    assert [m.id for m in db_issue.markers] == original_marker_ids

    # Composer can still mark an open producer issue as resolved.
    resolved = client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(submitter),
        json={"status": "resolved"},
    )
    assert resolved.status_code == 200
    assert resolved.json()["status"] == IssueStatus.RESOLVED.value

    # Composer cannot reopen a resolved issue (status-handler only).
    assert client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(submitter),
        json={"status": "open"},
    ).status_code == 403

    # Co-producer retains full edit and status-handler rights on producer issues in producer_revision.
    co_edit = client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(co_producer),
        json={
            "title": "Refined by co-producer",
            "markers": [{"marker_type": "point", "time_start": 4.5}],
            "status": "open",
        },
    )
    assert co_edit.status_code == 200, co_edit.text
    assert co_edit.json()["title"] == "Refined by co-producer"
    assert co_edit.json()["status"] == IssueStatus.OPEN.value
    assert [(m["marker_type"], m["time_start"]) for m in co_edit.json()["markers"]] == [("point", 4.5)]


def test_composer_cannot_edit_mastering_issue_during_mastering_revision(
    client, db_session, factory, auth_headers
):
    producer = factory.user(role="producer", username="producer_m4")
    mastering = factory.user(role="mastering_engineer", username="mastering_m4")
    submitter = factory.user(username="submitter_m4")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="mastering_revision",
    )
    issue = factory.issue(
        track=track,
        author=mastering,
        phase=IssuePhase.MASTERING,
        source_version_id=track.source_versions[-1].id,
    )
    original_description = issue.description
    original_marker_ids = [m.id for m in issue.markers]

    # Composer cannot edit content or wipe markers on mastering engineer's issue.
    assert client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(submitter),
        json={"description": "Composer rewrite"},
    ).status_code == 403
    assert client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(submitter),
        json={"markers": []},
    ).status_code == 403

    db_session.expire_all()
    db_issue = db_session.get(Issue, issue.id)
    assert db_issue.description == original_description
    assert [m.id for m in db_issue.markers] == original_marker_ids

    # Composer can still mark open -> resolved, and mastering engineer can edit & reopen.
    assert client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(submitter),
        json={"status": "resolved"},
    ).status_code == 200

    me_edit = client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(mastering),
        json={"description": "Clarified mastering note", "status": "open"},
    )
    assert me_edit.status_code == 200, me_edit.text
    assert me_edit.json()["description"] == "Clarified mastering note"
    assert me_edit.json()["status"] == IssueStatus.OPEN.value


def test_mastering_engineer_cannot_edit_final_review_issue_content_after_rollback_to_mastering(
    client, db_session, factory, auth_headers
):
    producer = factory.user(role="producer", username="producer_fr4")
    co_producer = factory.user(username="co_producer_fr4")
    mastering = factory.user(role="mastering_engineer", username="mastering_fr4")
    submitter = factory.user(username="submitter_fr4")

    circle = Circle(name="FR Circle", created_by=producer.id)
    db_session.add(circle)
    db_session.flush()
    db_session.add_all([
        CircleMember(circle_id=circle.id, user_id=producer.id, role="owner"),
        CircleMember(circle_id=circle.id, user_id=co_producer.id, role="co_producer"),
        CircleMember(circle_id=circle.id, user_id=submitter.id, role="member"),
    ])
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter, co_producer],
    )
    album.circle_id = circle.id
    db_session.commit()

    # Track was rolled back from final_review to mastering.
    track = factory.track(album=album, submitter=submitter, status="mastering")
    delivery = factory.master_delivery(track=track, uploaded_by=mastering, delivery_number=1)
    issue = factory.issue(
        track=track,
        author=producer,
        phase=IssuePhase.FINAL_REVIEW,
        master_delivery_id=delivery.id,
    )
    original_title = issue.title
    original_marker_ids = [m.id for m in issue.markers]

    # Mastering engineer must NOT overwrite producer's final_review issue content/markers.
    assert client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(mastering),
        json={"title": "Overwritten by ME"},
    ).status_code == 403
    assert client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(mastering),
        json={"markers": []},
    ).status_code == 403

    db_session.expire_all()
    db_issue = db_session.get(Issue, issue.id)
    assert db_issue.title == original_title
    assert [m.id for m in db_issue.markers] == original_marker_ids

    # Mastering engineer CAN still update status on the final_review issue.
    status_resp = client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(mastering),
        json={"status": "resolved"},
    )
    assert status_resp.status_code == 200
    assert status_resp.json()["status"] == IssueStatus.RESOLVED.value

    # Co-producer CAN still edit final_review issue content/markers, but not status.
    co_edit = client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(co_producer),
        json={"title": "Updated final review note"},
    )
    assert co_edit.status_code == 200
    assert co_edit.json()["title"] == "Updated final review note"
    assert client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(co_producer),
        json={"status": "open"},
    ).status_code == 403


def test_composer_cannot_edit_legacy_peer_issue_during_peer_revision(
    client, db_session, factory, auth_headers
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter_peer_rev")
    reviewer = factory.user(username="reviewer_peer_rev")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_revision",
        peer_reviewer=reviewer,
    )
    issue = factory.issue(
        track=track,
        author=reviewer,
        phase=IssuePhase.PEER,
        source_version_id=track.source_versions[-1].id,
    )

    assert client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(submitter),
        json={"description": "Composer tampering", "markers": []},
    ).status_code == 403
    assert client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(submitter),
        json={"status": "resolved"},
    ).status_code == 200
    assert client.patch(
        f"/api/issues/{issue.id}",
        headers=auth_headers(reviewer),
        json={"description": "Reviewer update", "status": "open"},
    ).status_code == 200


def test_request_comment_audio_upload_rejects_non_positive_size_and_passes_content_length(
    client, factory, auth_headers, monkeypatch
):
    monkeypatch.setattr("app.routers.issues.settings.R2_ENABLED", True)
    captured: list[tuple[str, str, int | None]] = []

    def fake_generate_upload_url(object_key: str, content_type: str, content_length: int | None = None) -> str:
        captured.append((object_key, content_type, content_length))
        return f"https://upload.example.com/{object_key}"

    monkeypatch.setitem(
        sys.modules,
        "app.services.r2",
        SimpleNamespace(
            make_object_key=lambda prefix, record_id, filename: f"{prefix}/{record_id}/{filename}",
            generate_upload_url=fake_generate_upload_url,
        ),
    )

    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter_r2_cl")
    reviewer = factory.user(username="reviewer_r2_cl")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter, reviewer])
    track = factory.track(
        album=album,
        submitter=submitter,
        status="peer_review",
        peer_reviewer=reviewer,
    )
    issue = factory.issue(
        track=track,
        author=reviewer,
        phase=IssuePhase.PEER,
        source_version_id=track.source_versions[-1].id,
    )

    for bad_size in (0, -128):
        resp = client.post(
            f"/api/issues/{issue.id}/comments/request-audio-upload",
            headers=auth_headers(reviewer),
            json={"files": [{"filename": "clip.wav", "content_type": "audio/wav", "file_size": bad_size}]},
        )
        assert resp.status_code == 422

    ok = client.post(
        f"/api/issues/{issue.id}/comments/request-audio-upload",
        headers=auth_headers(reviewer),
        json={"files": [{"filename": "clip.wav", "content_type": "audio/wav", "file_size": 2048}]},
    )
    assert ok.status_code == 200, ok.text
    assert len(captured) == 1
    assert captured[0][1] == "audio/wav"
    assert captured[0][2] == 2048
