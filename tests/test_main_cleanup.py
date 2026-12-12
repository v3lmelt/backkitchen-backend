import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from app.services import maintenance as maintenance_module
from app.models.admin_audit_log import AdminAuditLog
from app.models.album import Album
from app.models.circle import Circle
from app.models.invitation import Invitation
from app.models.issue import IssuePhase
from app.models.notification import Notification
from app.models.track import RejectionMode, Track, TrackStatus
from app.models.track_source_version import TrackSourceVersion
from app.services import cleanup as cleanup_service


def test_delete_file_handles_local_relative_and_r2(upload_dir, monkeypatch):
    relative = upload_dir / "relative.wav"
    relative.write_bytes(b"audio")

    deleted_keys: list[str] = []
    monkeypatch.setattr(maintenance_module.settings, "UPLOAD_DIR", str(upload_dir))
    monkeypatch.setitem(sys.modules, "app.services.r2", SimpleNamespace(delete_object=lambda key: deleted_keys.append(key)))

    maintenance_module._delete_file("relative.wav", "local")
    maintenance_module._delete_file("r2/key.wav", "r2")

    assert relative.exists() is False
    assert deleted_keys == ["r2/key.wav"]


def test_delete_file_handles_upload_prefixed_relative_path(upload_dir, monkeypatch):
    # ``_save_upload`` persists ``uploads/abc.mp3`` (upload dir prefix already
    # included). The old code double-prefixed into ``uploads/uploads/...`` and
    # silently failed to delete. Verify the real file is removed.
    prefixed = upload_dir / "prefixed.wav"
    prefixed.write_bytes(b"audio")

    monkeypatch.setattr(maintenance_module.settings, "UPLOAD_DIR", str(upload_dir))

    maintenance_module._delete_file("uploads/prefixed.wav", "local")

    assert prefixed.exists() is False


def test_run_expired_source_cleanup_deletes_prefixed_local_file_and_source_audio_404(
    client,
    db_session,
    session_factory,
    factory,
    upload_dir,
    auth_headers,
    monkeypatch,
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    submitter = factory.user()
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter])

    version_file = upload_dir / "prefixed-version.wav"
    track_file = upload_dir / "prefixed-track.wav"
    version_file.write_bytes(b"version")
    track_file.write_bytes(b"track")

    track = factory.track(
        album=album,
        submitter=submitter,
        status=TrackStatus.REJECTED.value,
        rejection_mode=RejectionMode.FINAL,
        file_path="uploads/prefixed-track.wav",
    )
    source_version = track.source_versions[-1]
    source_version.file_path = "uploads/prefixed-version.wav"
    source_version.expires_at = datetime.now(timezone.utc) - timedelta(days=1)
    db_session.commit()
    source_version_id = source_version.id

    monkeypatch.setattr(maintenance_module, "SessionLocal", session_factory)

    cleaned = maintenance_module._run_expired_source_cleanup()

    db_session.expire_all()
    refreshed_version = db_session.get(TrackSourceVersion, source_version_id)
    refreshed_track = db_session.get(Track, track.id)

    assert cleaned == 2
    assert version_file.exists() is False
    assert track_file.exists() is False
    assert refreshed_version is not None
    assert refreshed_version.file_path is None
    assert refreshed_track is not None
    assert refreshed_track.file_path is None

    # Expired source version no longer has an audio file → 404.
    response = client.get(
        f"/api/tracks/{track.id}/source-versions/{source_version_id}/audio",
        headers=auth_headers(submitter),
    )
    assert response.status_code == 404


def test_run_expired_source_cleanup_clears_expired_versions_and_rejected_track_file(
    db_session,
    session_factory,
    factory,
    upload_dir,
    monkeypatch,
):
    producer = factory.user(role="producer")
    mastering = factory.user(username="mastering")
    submitter = factory.user(username="submitter")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter])

    track_file = upload_dir / "track-current.wav"
    version_file = upload_dir / "track-version.wav"
    track_file.write_bytes(b"track")
    version_file.write_bytes(b"version")

    track = factory.track(
        album=album,
        submitter=submitter,
        status=TrackStatus.REJECTED.value,
        rejection_mode=RejectionMode.FINAL,
        file_path=str(track_file),
    )
    source_version = track.source_versions[-1]
    source_version.file_path = str(version_file)
    source_version.expires_at = datetime.now(timezone.utc) - timedelta(days=1)
    db_session.commit()

    deleted: list[tuple[str, str]] = []
    monkeypatch.setattr(maintenance_module, "SessionLocal", session_factory)
    monkeypatch.setattr(maintenance_module, "_delete_file", lambda path, backend: deleted.append((path, backend)))

    cleaned = maintenance_module._run_expired_source_cleanup()

    db_session.expire_all()
    refreshed_track = db_session.get(Track, track.id)
    refreshed_version = db_session.get(TrackSourceVersion, source_version.id)

    assert cleaned == 2
    assert refreshed_track is not None
    assert refreshed_track.file_path is None
    assert refreshed_version is not None
    assert refreshed_version.file_path is None
    assert deleted == [
        (str(version_file), "local"),
        (str(track_file), "local"),
    ]


def test_run_archived_track_cleanup_deletes_expired_tracks_and_cleans_files(
    db_session,
    session_factory,
    factory,
    monkeypatch,
):
    producer = factory.user(role="producer")
    mastering = factory.user(username="mastering")
    submitter = factory.user(username="submitter")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter])

    expired_track = factory.track(album=album, submitter=submitter)
    expired_track.archived_at = datetime.now(timezone.utc) - timedelta(days=30)
    expired_track_id = expired_track.id
    recent_track = factory.track(album=album, submitter=submitter)
    recent_track.archived_at = datetime.now(timezone.utc) - timedelta(days=1)
    recent_track_id = recent_track.id
    db_session.commit()

    cleanup_calls: list[tuple[list[Path], list[str]]] = []
    monkeypatch.setattr(maintenance_module, "SessionLocal", session_factory)
    monkeypatch.setattr(cleanup_service, "collect_track_files", lambda track: ([Path(f"track-{track.id}.wav")], [f"r2/{track.id}"]))
    monkeypatch.setattr(cleanup_service, "cleanup_files", lambda local_paths, r2_keys: cleanup_calls.append((local_paths, r2_keys)))

    deleted = maintenance_module._run_archived_track_cleanup()

    db_session.expire_all()

    assert deleted == 1
    assert db_session.get(Track, expired_track_id) is None
    assert db_session.get(Track, recent_track_id) is not None
    assert cleanup_calls == [([Path(f"track-{expired_track_id}.wav")], [f"r2/{expired_track_id}"])]


def test_run_archived_album_cleanup_deletes_expired_albums_and_cleans_files(
    db_session,
    session_factory,
    factory,
    monkeypatch,
):
    producer = factory.user(role="producer")
    mastering = factory.user(username="mastering")
    expired_album = factory.album(producer=producer, mastering_engineer=mastering, members=[producer], title="Expired")
    expired_album.archived_at = datetime.now(timezone.utc) - timedelta(days=30)
    expired_album_id = expired_album.id
    recent_album = factory.album(producer=producer, mastering_engineer=mastering, members=[producer], title="Recent")
    recent_album.archived_at = datetime.now(timezone.utc) - timedelta(days=1)
    recent_album_id = recent_album.id
    db_session.commit()

    cleanup_calls: list[tuple[list[Path], list[str]]] = []
    monkeypatch.setattr(maintenance_module, "SessionLocal", session_factory)
    monkeypatch.setattr(cleanup_service, "collect_album_files", lambda album: ([Path(f"album-{album.id}.zip")], [f"r2/album-{album.id}"]))
    monkeypatch.setattr(cleanup_service, "cleanup_files", lambda local_paths, r2_keys: cleanup_calls.append((local_paths, r2_keys)))

    deleted = maintenance_module._run_archived_album_cleanup()

    db_session.expire_all()

    assert deleted == 1
    assert db_session.get(Album, expired_album_id) is None
    assert db_session.get(Album, recent_album_id) is not None
    assert cleanup_calls == [([Path(f"album-{expired_album_id}.zip")], [f"r2/album-{expired_album_id}"])]


def test_run_archived_track_cleanup_preserves_audit_logs_and_nullifies_fk(
    db_session,
    session_factory,
    factory,
    monkeypatch,
):
    producer = factory.user(role="producer")
    mastering = factory.user(username="mastering-audit")
    submitter = factory.user(username="submitter-audit")
    album = factory.album(producer=producer, mastering_engineer=mastering, members=[submitter])

    expired_track = factory.track(album=album, submitter=submitter)
    expired_track.archived_at = datetime.now(timezone.utc) - timedelta(days=30)
    source_version = expired_track.source_versions[-1]
    factory.issue(
        track=expired_track,
        author=producer,
        phase=IssuePhase.PEER,
        source_version_id=source_version.id,
    )
    notif = factory.notification(user=submitter, related_track_id=expired_track.id)
    audit_log = AdminAuditLog(
        actor_user_id=producer.id,
        action="track_archived",
        entity_type="track",
        entity_id=expired_track.id,
        album_id=album.id,
        track_id=expired_track.id,
    )
    db_session.add(audit_log)
    db_session.commit()
    expired_track_id = expired_track.id
    audit_log_id = audit_log.id
    notif_id = notif.id

    cleanup_calls: list[tuple[list[Path], list[str]]] = []
    monkeypatch.setattr(maintenance_module, "SessionLocal", session_factory)
    monkeypatch.setattr(cleanup_service, "collect_track_files", lambda track: ([], []))
    monkeypatch.setattr(cleanup_service, "cleanup_files", lambda local_paths, r2_keys: cleanup_calls.append((local_paths, r2_keys)))

    deleted = maintenance_module._run_archived_track_cleanup()

    db_session.expire_all()
    assert deleted == 1
    assert db_session.get(Track, expired_track_id) is None
    kept_audit = db_session.get(AdminAuditLog, audit_log_id)
    assert kept_audit is not None
    assert kept_audit.track_id is None
    assert kept_audit.album_id == album.id
    assert kept_audit.entity_id == expired_track_id
    kept_notif = db_session.get(Notification, notif_id)
    assert kept_notif is not None
    assert kept_notif.related_track_id is None


def test_run_archived_album_cleanup_deletes_album_with_invitation_and_audit_logs(
    db_session,
    session_factory,
    factory,
    monkeypatch,
):
    producer = factory.user(role="producer")
    mastering = factory.user(role="mastering_engineer")
    member = factory.user(username="member")
    expired_album = factory.album(
        producer=producer,
        mastering_engineer=mastering,
        members=[member],
        title="Expired With FK Rows",
    )
    expired_album.archived_at = datetime.now(timezone.utc) - timedelta(days=30)
    album_track = factory.track(album=expired_album, submitter=member)
    factory.issue(
        track=album_track,
        author=producer,
        phase=IssuePhase.PEER,
        source_version_id=album_track.source_versions[-1].id,
    )
    invitation = factory.invitation(album=expired_album, user=member, invited_by=producer)
    album_audit = AdminAuditLog(
        actor_user_id=producer.id,
        action="archive_album",
        entity_type="album",
        entity_id=expired_album.id,
        album_id=expired_album.id,
    )
    track_audit_with_album = AdminAuditLog(
        actor_user_id=producer.id,
        action="track_archived",
        entity_type="track",
        entity_id=album_track.id,
        album_id=expired_album.id,
        track_id=album_track.id,
    )
    track_audit_track_only = AdminAuditLog(
        actor_user_id=producer.id,
        action="track_force_status",
        entity_type="track",
        entity_id=album_track.id,
        album_id=None,
        track_id=album_track.id,
    )
    db_session.add_all([album_audit, track_audit_with_album, track_audit_track_only])
    db_session.commit()
    expired_album_id = expired_album.id
    album_track_id = album_track.id
    invitation_id = invitation.id
    album_audit_id = album_audit.id
    track_audit_with_album_id = track_audit_with_album.id
    track_audit_track_only_id = track_audit_track_only.id

    cleanup_calls: list[tuple[list[Path], list[str]]] = []
    monkeypatch.setattr(maintenance_module, "SessionLocal", session_factory)
    monkeypatch.setattr(cleanup_service, "collect_album_files", lambda album: ([], []))
    monkeypatch.setattr(cleanup_service, "cleanup_files", lambda local_paths, r2_keys: cleanup_calls.append((local_paths, r2_keys)))

    deleted = maintenance_module._run_archived_album_cleanup()

    db_session.expire_all()
    assert deleted == 1
    assert db_session.get(Album, expired_album_id) is None
    assert db_session.get(Track, album_track_id) is None
    assert db_session.get(Invitation, invitation_id) is None

    kept_album_audit = db_session.get(AdminAuditLog, album_audit_id)
    assert kept_album_audit is not None
    assert kept_album_audit.album_id is None
    assert kept_album_audit.entity_id == expired_album_id

    kept_track_audit_1 = db_session.get(AdminAuditLog, track_audit_with_album_id)
    assert kept_track_audit_1 is not None
    assert kept_track_audit_1.album_id is None
    assert kept_track_audit_1.track_id is None
    assert kept_track_audit_1.entity_id == album_track_id

    kept_track_audit_2 = db_session.get(AdminAuditLog, track_audit_track_only_id)
    assert kept_track_audit_2 is not None
    assert kept_track_audit_2.album_id is None
    assert kept_track_audit_2.track_id is None
    assert kept_track_audit_2.entity_id == album_track_id
