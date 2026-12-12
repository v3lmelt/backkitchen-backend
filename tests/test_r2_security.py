import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, unquote, urlsplit

import boto3
import botocore.auth
import pytest
from botocore.config import Config
from botocore.httpsession import URLLib3Session
from fastapi import HTTPException

from app.config import MAX_AUDIO_UPLOAD_SIZE, settings
from app.models.comment import Comment
from app.models.comment_audio import CommentAudio
from app.models.discussion import TrackDiscussion, TrackDiscussionAudio
from app.models.issue import IssuePhase, IssueStatus
from app.models.issue_audio import IssueAudio
from app.security import create_access_token
from app.services import r2
from app.services.attachments import verify_r2_audio_keys


@pytest.fixture
def signed_r2(monkeypatch):
    def reject_network(*_args, **_kwargs):
        pytest.fail("R2 capability tests must not make network requests")

    monkeypatch.setattr(URLLib3Session, "send", reject_network)
    monkeypatch.setattr(
        botocore.auth,
        "get_current_datetime",
        lambda: datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
    )
    client = boto3.client(
        "s3",
        endpoint_url="https://r2.example.invalid",
        aws_access_key_id="test-access-key",
        aws_secret_access_key="test-secret-key",
        region_name="auto",
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )
    signing_requests = []

    def record_signing(request, **_kwargs):
        signing_requests.append(request)

    client.meta.events.register("before-sign.s3", record_signing)
    monkeypatch.setattr(r2, "get_r2_client", lambda: client)
    monkeypatch.setattr(r2.settings, "R2_BUCKET_NAME", "test-audio")
    monkeypatch.setattr(r2.settings, "R2_PRESIGNED_UPLOAD_EXPIRY", 900)
    try:
        yield signing_requests
    finally:
        client.close()


def _assert_signed_download(url, object_key):
    parsed = urlsplit(url)
    query = parse_qs(parsed.query)
    assert parsed.scheme == "https"
    assert parsed.netloc == "r2.example.invalid"
    assert unquote(parsed.path) == f"/test-audio/{object_key}"
    assert query["X-Amz-Algorithm"] == ["AWS4-HMAC-SHA256"]
    assert query["X-Amz-Expires"] == ["300"]
    assert query["X-Amz-Date"] == ["20260102T030405Z"]
    assert query["response-cache-control"] == ["private, no-store"]
    assert len(query["X-Amz-Signature"][0]) == 64


def test_download_url_is_short_lived_signed_get_without_network(signed_r2):
    object_key = "tracks/42/source/reference + 中文.wav"
    url = r2.generate_download_url(object_key)

    _assert_signed_download(url, object_key)
    assert len(signed_r2) == 1
    assert signed_r2[0].method == "GET"


def test_upload_url_signs_private_no_store_cache_control(signed_r2):
    object_key = "tracks/42/source/reference.wav"
    url = r2.generate_upload_url(object_key, "audio/wav")
    parsed = urlsplit(url)
    query = parse_qs(parsed.query)

    assert unquote(parsed.path) == f"/test-audio/{object_key}"
    assert query["X-Amz-Expires"] == ["900"]
    assert query["X-Amz-SignedHeaders"] == ["cache-control;content-type;host"]
    assert len(query["X-Amz-Signature"][0]) == 64
    assert len(signed_r2) == 1
    assert signed_r2[0].method == "PUT"
    assert signed_r2[0].headers["Cache-Control"] == "private, no-store"
    assert signed_r2[0].headers["Content-Type"] == "audio/wav"


def test_upload_url_signs_content_length_when_provided(signed_r2):
    object_key = "tracks/42/source/reference.wav"
    url = r2.generate_upload_url(object_key, "audio/wav", content_length=1234)
    parsed = urlsplit(url)
    query = parse_qs(parsed.query)

    assert unquote(parsed.path) == f"/test-audio/{object_key}"
    assert query["X-Amz-Expires"] == ["900"]
    assert query["X-Amz-SignedHeaders"] == ["cache-control;content-length;content-type;host"]
    assert len(query["X-Amz-Signature"][0]) == 64
    assert len(signed_r2) == 1
    assert signed_r2[0].method == "PUT"
    assert signed_r2[0].headers["Cache-Control"] == "private, no-store"
    assert signed_r2[0].headers["Content-Length"] == "1234"
    assert signed_r2[0].headers["Content-Type"] == "audio/wav"


@pytest.mark.parametrize(
    ("reported_size", "expected_status", "expected_detail"),
    [
        (0, 400, "empty"),
        (MAX_AUDIO_UPLOAD_SIZE + 1, 413, "too large"),
    ],
)
def test_confirm_track_upload_rejects_invalid_r2_object_size_before_download(
    client,
    factory,
    auth_headers,
    monkeypatch,
    reported_size,
    expected_status,
    expected_detail,
):
    monkeypatch.setattr(settings, "R2_ENABLED", True)
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user()
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter])

    deleted_keys: list[str] = []

    def fail_download(_key):
        pytest.fail("download_to_temp must not be called for invalid R2 object sizes")

    monkeypatch.setitem(
        sys.modules,
        "app.services.r2",
        SimpleNamespace(
            get_object_size=lambda _key: reported_size,
            delete_object=lambda key: deleted_keys.append(key),
            download_to_temp=fail_download,
        ),
    )

    object_key = f"tracks/new/source/{submitter.id}/bad.wav"
    response = client.post(
        "/api/tracks/confirm-upload",
        headers=auth_headers(submitter),
        json={
            "upload_id": "upload-size-check",
            "object_key": object_key,
            "album_id": album.id,
            "title": "Bad Size Track",
            "artist": "Nova",
            "composer_ids": [submitter.id],
        },
    )

    assert response.status_code == expected_status
    assert expected_detail in response.json()["detail"].lower()
    assert deleted_keys == [object_key]


@pytest.mark.parametrize("bad_size", [0, -1])
def test_request_upload_endpoints_reject_non_positive_file_size(
    client,
    factory,
    auth_headers,
    monkeypatch,
    bad_size,
):
    monkeypatch.setattr(settings, "R2_ENABLED", True)
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user()
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter])
    track = factory.track(album=album, submitter=submitter, status="mastering")

    track_resp = client.post(
        "/api/tracks/request-upload",
        headers=auth_headers(submitter),
        json={
            "filename": "zero.wav",
            "content_type": "audio/wav",
            "file_size": bad_size,
            "album_id": album.id,
            "title": "Zero Track",
            "artist": "Nova",
            "composer_ids": [submitter.id],
        },
    )
    discussion_resp = client.post(
        f"/api/tracks/{track.id}/discussions/request-audio-upload",
        headers=auth_headers(mastering),
        json={"files": [{"filename": "zero.wav", "content_type": "audio/wav", "file_size": bad_size}]},
    )

    assert track_resp.status_code == 422
    assert "greater than zero" in track_resp.json()["detail"].lower()
    assert discussion_resp.status_code == 422
    assert "greater than zero" in discussion_resp.json()["detail"].lower()


@pytest.mark.parametrize(
    ("reported_size", "expected_status", "should_delete"),
    [
        (None, 400, False),
        (0, 400, True),
        (MAX_AUDIO_UPLOAD_SIZE + 1, 413, True),
    ],
)
def test_verify_r2_audio_keys_enforces_size_limits_and_cleans_up_invalid_objects(
    client,
    factory,
    auth_headers,
    monkeypatch,
    reported_size,
    expected_status,
    should_delete,
):
    monkeypatch.setattr(settings, "R2_ENABLED", True)
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user()
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter])
    track = factory.track(album=album, submitter=submitter, status="mastering")

    deleted_keys: list[str] = []

    def fail_download(_key):
        pytest.fail("download_to_temp must not be called when verify_r2_audio_keys fails")

    monkeypatch.setitem(
        sys.modules,
        "app.services.r2",
        SimpleNamespace(
            get_object_size=lambda _key: reported_size,
            delete_object=lambda key: deleted_keys.append(key),
            download_to_temp=fail_download,
        ),
    )

    key = f"discussions/{track.id}/0/bad.wav"
    with pytest.raises(HTTPException) as exc_info:
        verify_r2_audio_keys([key], expected_prefix=f"discussions/{track.id}/0")
    assert exc_info.value.status_code == expected_status
    assert deleted_keys == ([key] if should_delete else [])

    deleted_keys.clear()
    response = client.post(
        f"/api/tracks/{track.id}/discussions",
        headers=auth_headers(mastering),
        data={
            "content": "R2 invalid size check",
            "phase": "mastering",
            "audio_object_keys": key,
            "audio_original_filenames": "bad.wav",
        },
    )
    assert response.status_code == expected_status
    assert deleted_keys == ([key] if should_delete else [])


@pytest.fixture(params=["issue", "comment", "discussion"])
def audio_asset(request, db_session, factory):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer = factory.user(username="reviewer")
    outsider = factory.user(username="outsider")
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter, reviewer],
    )
    track = factory.track(
        album=album,
        submitter=submitter,
        peer_reviewer=reviewer,
        status="peer_review",
    )
    kind = request.param
    object_key = f"tracks/{track.id}/{kind}/reference + 中文.wav"
    values = {
        "file_path": object_key,
        "storage_backend": "r2",
        "original_filename": "reference.wav",
    }
    issue = None
    comment = None
    discussion = None
    if kind in {"issue", "comment"}:
        issue = factory.issue(
            track=track,
            author=reviewer,
            phase=IssuePhase.PEER,
            source_version_id=track.source_versions[-1].id,
        )
    if kind == "issue":
        audio = IssueAudio(issue_id=issue.id, **values)
    elif kind == "comment":
        comment = Comment(issue_id=issue.id, author_id=reviewer.id, content="Audio note")
        db_session.add(comment)
        db_session.flush()
        audio = CommentAudio(comment_id=comment.id, **values)
    else:
        discussion = TrackDiscussion(
            track_id=track.id,
            author_id=reviewer.id,
            content="Audio discussion",
            phase="general",
        )
        db_session.add(discussion)
        db_session.flush()
        audio = TrackDiscussionAudio(discussion_id=discussion.id, **values)
    db_session.add(audio)
    db_session.commit()
    return SimpleNamespace(
        kind=kind,
        audio=audio,
        url=f"/api/{kind}-audios/{audio.id}/file",
        producer=producer,
        submitter=submitter,
        reviewer=reviewer,
        outsider=outsider,
        issue=issue,
        comment=comment,
        discussion=discussion,
    )


@pytest.mark.parametrize("resolve", [None, "json"])
@pytest.mark.parametrize("authentication", ["bearer", "token"])
def test_authorized_attachment_api_returns_uncacheable_signed_url(
    client, auth_headers, audio_asset, signed_r2, resolve, authentication
):
    params = {"resolve": resolve} if resolve else {}
    headers = {}
    if authentication == "bearer":
        headers = auth_headers(audio_asset.producer)
    else:
        params["token"] = create_access_token(audio_asset.producer)
    response = client.get(
        audio_asset.url, params=params, headers=headers, follow_redirects=False
    )

    assert response.headers["cache-control"] == "private, no-store"
    if resolve == "json":
        assert response.status_code == 200
        url = response.json()["url"]
    else:
        assert response.status_code == 302
        url = response.headers["location"]
    _assert_signed_download(url, audio_asset.audio.file_path)
    assert len(signed_r2) == 1
    assert signed_r2[0].method == "GET"


@pytest.mark.parametrize("resolve", [None, "json"])
@pytest.mark.parametrize("authentication", ["none", "bearer", "token"])
def test_unauthorized_attachment_api_rejects_before_signing(
    client, auth_headers, audio_asset, signed_r2, resolve, authentication
):
    params = {"resolve": resolve} if resolve else {}
    headers = {}
    if authentication == "bearer":
        headers = auth_headers(audio_asset.outsider)
    elif authentication == "token":
        params["token"] = create_access_token(audio_asset.outsider)
    response = client.get(
        audio_asset.url, params=params, headers=headers, follow_redirects=False
    )

    assert response.status_code == (401 if authentication == "none" else 403)
    assert signed_r2 == []


@pytest.mark.parametrize("resolve", [None, "json"])
def test_hidden_attachment_rejects_track_composer_before_signing(
    client, db_session, auth_headers, audio_asset, signed_r2, resolve
):
    if audio_asset.kind == "issue":
        audio_asset.issue.status = IssueStatus.PENDING_DISCUSSION
    elif audio_asset.kind == "comment":
        audio_asset.comment.visibility = "internal"
    else:
        audio_asset.discussion.visibility = "internal"
    db_session.commit()
    response = client.get(
        audio_asset.url,
        params={"resolve": resolve} if resolve else {},
        headers=auth_headers(audio_asset.submitter),
        follow_redirects=False,
    )

    assert response.status_code == (403 if audio_asset.kind == "discussion" else 404)
    assert signed_r2 == []


@pytest.mark.parametrize("audio_asset", ["discussion"], indirect=True)
@pytest.mark.parametrize("resolve", [None, "json"])
def test_mastering_discussion_rejects_peer_reviewer_before_signing(
    client, db_session, auth_headers, audio_asset, signed_r2, resolve
):
    audio_asset.discussion.phase = "mastering"
    db_session.commit()
    response = client.get(
        audio_asset.url,
        params={"resolve": resolve} if resolve else {},
        headers=auth_headers(audio_asset.reviewer),
        follow_redirects=False,
    )

    assert response.status_code == 403
    assert signed_r2 == []
