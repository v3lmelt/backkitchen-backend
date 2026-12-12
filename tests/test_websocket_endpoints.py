import logging
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import app.main as main
from app.models.stage_assignment import StageAssignment
from app.security import create_access_token


@pytest.fixture
def websocket_client(session_factory, monkeypatch):
    monkeypatch.setattr(main, "SessionLocal", session_factory)
    main.track_manager.active_connections.clear()
    main.track_manager._total_count = 0
    main.notification_manager.active_connections.clear()
    main.notification_manager._total_count = 0

    app = FastAPI()
    app.websocket("/ws/tracks/{track_id}")(main.websocket_track)
    app.websocket("/ws/notifications")(main.websocket_notifications)
    with TestClient(app) as client:
        yield client

    main.track_manager.active_connections.clear()
    main.track_manager._total_count = 0
    main.notification_manager.active_connections.clear()
    main.notification_manager._total_count = 0


def _assert_ws_rejected(client: TestClient, url: str, code: int) -> None:
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(url):
            pass
    assert exc_info.value.code == code


@pytest.mark.parametrize("assignment_status", ["pending", "completed"])
def test_track_websocket_allows_active_stage_assignment_without_legacy_reviewer(
    websocket_client,
    db_session,
    factory,
    assignment_status,
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer = factory.user(username="assigned-reviewer")
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter, reviewer],
    )
    track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=None)
    db_session.add(
        StageAssignment(
            track_id=track.id,
            stage_id="peer_review",
            user_id=reviewer.id,
            status=assignment_status,
        )
    )
    db_session.commit()

    token = create_access_token(reviewer)
    with websocket_client.websocket_connect(f"/ws/tracks/{track.id}?token={token}") as ws:
        ws.send_text('{"type":"ping"}')
        message = ws.receive_json()

    assert message == {"type": "pong"}


def test_track_websocket_rejects_regular_member_without_track_access(
    websocket_client,
    factory,
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    member = factory.user(username="regular-member")
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter, member],
    )
    track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=None)

    _assert_ws_rejected(
        websocket_client,
        f"/ws/tracks/{track.id}?token={create_access_token(member)}",
        4003,
    )


@pytest.mark.parametrize("participant", ["submitter", "producer", "mastering"])
def test_track_websocket_allows_existing_track_participants(
    websocket_client,
    factory,
    participant,
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter])
    track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=None)
    user = {"submitter": submitter, "producer": producer, "mastering": mastering}[participant]

    with websocket_client.websocket_connect(f"/ws/tracks/{track.id}?token={create_access_token(user)}") as ws:
        ws.send_text('{"type":"ping"}')
        message = ws.receive_json()

    assert message == {"type": "pong"}


@pytest.mark.parametrize("state", ["revoked", "suspended", "deleted"])
@pytest.mark.parametrize("channel", ["track", "notification"])
def test_websockets_reject_unusable_token_user(
    websocket_client,
    db_session,
    factory,
    state,
    channel,
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    reviewer = factory.user(username=f"{state}-{channel}-reviewer")
    album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[submitter, reviewer],
    )
    track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=None)
    db_session.add(
        StageAssignment(
            track_id=track.id,
            stage_id="peer_review",
            user_id=reviewer.id,
            status="pending",
        )
    )
    db_session.commit()

    token = create_access_token(reviewer)
    if state == "revoked":
        reviewer.session_version += 1
    elif state == "suspended":
        reviewer.suspended_at = datetime.now(timezone.utc)
    else:
        reviewer.deleted_at = datetime.now(timezone.utc)
    db_session.commit()

    url = (
        f"/ws/tracks/{track.id}?token={token}"
        if channel == "track"
        else f"/ws/notifications?token={token}"
    )
    _assert_ws_rejected(websocket_client, url, 4001)


def test_track_websocket_logs_unexpected_handshake_errors(
    websocket_client,
    factory,
    monkeypatch,
    caplog,
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter])
    track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=None)

    def fail_visibility(*_args, **_kwargs):
        raise RuntimeError("visibility exploded")

    monkeypatch.setattr(main, "ensure_track_visibility", fail_visibility)

    with caplog.at_level(logging.ERROR, logger="app.websocket"):
        _assert_ws_rejected(
            websocket_client,
            f"/ws/tracks/{track.id}?token={create_access_token(submitter)}",
            1011,
        )

    assert "track_ws_rejected" in caplog.text
    assert "reason=unexpected_error" in caplog.text
    assert "visibility exploded" in caplog.text


def test_notification_websocket_logs_unexpected_handshake_errors(
    websocket_client,
    factory,
    monkeypatch,
    caplog,
):
    user = factory.user(username="notification-user")
    token = create_access_token(user)

    def fail_session():
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(main, "SessionLocal", fail_session)

    with caplog.at_level(logging.ERROR, logger="app.websocket"):
        _assert_ws_rejected(websocket_client, f"/ws/notifications?token={token}", 1011)

    assert "notification_ws_rejected" in caplog.text
    assert "reason=unexpected_error" in caplog.text
    assert "database unavailable" in caplog.text


def test_track_websocket_does_not_relay_forged_client_messages_or_broadcast_pong(
    websocket_client,
    factory,
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter])
    track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=None)

    submitter_url = f"/ws/tracks/{track.id}?token={create_access_token(submitter)}"
    producer_url = f"/ws/tracks/{track.id}?token={create_access_token(producer)}"

    with (
        websocket_client.websocket_connect(submitter_url) as ws_sender,
        websocket_client.websocket_connect(producer_url) as ws_peer,
    ):
        assert main.track_manager._total_count == 2
        ws_sender.send_text('{"type":"track_updated","track_id":999}')
        ws_sender.send_text('{"type":"discussion_event","event":"created","discussion_id":1}')
        ws_sender.send_text('{"type":"ping"}')
        assert ws_sender.receive_json() == {"type": "pong"}

        marker = {"type": "server_marker", "track_id": track.id}
        websocket_client.portal.call(main.track_manager.broadcast, track.id, marker)

        assert ws_sender.receive_json() == marker
        assert ws_peer.receive_json() == marker

    assert main.track_manager._total_count == 0
    assert track.id not in main.track_manager.active_connections


def test_track_websocket_ignores_malformed_json_and_binary_frames_without_leaking_slots(
    websocket_client,
    factory,
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter])
    track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=None)

    with websocket_client.websocket_connect(
        f"/ws/tracks/{track.id}?token={create_access_token(submitter)}"
    ) as ws:
        assert main.track_manager._total_count == 1
        ws.send_text("null")
        ws.send_text("123")
        ws.send_text("[1, 2, 3]")
        ws.send_text("not-valid-json")
        ws.send_bytes(b"\x00\x01\x02\x03")
        ws.send_text('{"type":"ping"}')
        assert ws.receive_json() == {"type": "pong"}

    assert main.track_manager._total_count == 0
    assert track.id not in main.track_manager.active_connections


def test_notification_websocket_handles_ping_malformed_frames_and_cleans_up_slots(
    websocket_client,
    factory,
):
    user = factory.user(username="notif-heartbeat-user")
    token = create_access_token(user)

    with websocket_client.websocket_connect(f"/ws/notifications?token={token}") as ws:
        assert main.notification_manager._total_count == 1
        ws.send_text("null")
        ws.send_text("123")
        ws.send_text("not-valid-json")
        ws.send_bytes(b"\xff\x00")
        ws.send_text('{"type":"ping"}')
        assert ws.receive_json() == {"type": "pong"}

    assert main.notification_manager._total_count == 0
    assert user.id not in main.notification_manager.active_connections


@pytest.mark.parametrize("channel", ["track", "notification"])
def test_websockets_release_slot_on_unexpected_loop_exception(
    websocket_client,
    factory,
    monkeypatch,
    channel,
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user(username="submitter")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter])
    track = factory.track(album=album, submitter=submitter, status="peer_review", peer_reviewer=None)

    async def explode(_websocket):
        raise RuntimeError("receive loop boom")

    monkeypatch.setattr(main, "_serve_websocket_heartbeat", explode)
    url = (
        f"/ws/tracks/{track.id}?token={create_access_token(submitter)}"
        if channel == "track"
        else f"/ws/notifications?token={create_access_token(submitter)}"
    )

    with pytest.raises(RuntimeError, match="receive loop boom"):
        with websocket_client.websocket_connect(url):
            pass

    assert main.track_manager._total_count == 0
    assert main.track_manager.active_connections == {}
    assert main.notification_manager._total_count == 0
    assert main.notification_manager.active_connections == {}
