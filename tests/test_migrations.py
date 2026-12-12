import os
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest


BACKEND_ROOT = Path(__file__).resolve().parents[1]
PRE_ADMIN_GOVERNANCE_REVISION = "f3a2b1c4d5e6"
PRE_AUDIT_LOG_REVISION = "f4b5c6d7e8f9"
PRE_TRACK_DELETE_INTEGRITY_REVISION = "n1o2p3q4r5s6"
PRE_ASSIGNMENT_DEDUPE_REVISION = "p2q3r4s5t6u7"
HEAD_REVISION = "c5d6e7f8a9b0"


def test_advisory_spec_migration_preserves_legacy_workflow_data(tmp_path):
    path = tmp_path / "legacy-handoff.db"
    spec = json.dumps({"enabled": True, "allowed_containers": ["wav"], "allowed_sample_rates_hz": [48000], "allowed_sample_formats": ["pcm_s24"]})
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE alembic_version(version_num VARCHAR(32));
            INSERT INTO alembic_version VALUES ('y1z2a3b4c5d6');
            CREATE TABLE albums(id INTEGER PRIMARY KEY, premaster_spec TEXT);
            CREATE TABLE tracks(id INTEGER PRIMARY KEY, premaster_spec_override TEXT, status TEXT, workflow_cycle INTEGER);
            CREATE TABLE premaster_handoffs(id INTEGER PRIMARY KEY, status TEXT, source_version_id INTEGER);
            INSERT INTO premaster_handoffs VALUES (1, 'pending', 7);
            CREATE TABLE track_source_versions(id INTEGER PRIMARY KEY, file_path TEXT, purpose TEXT);
            INSERT INTO track_source_versions VALUES (7, '/keep/source.wav', 'premaster');
            CREATE TABLE master_deliveries(id INTEGER PRIMARY KEY, file_path TEXT);
            INSERT INTO master_deliveries VALUES (8, '/keep/master.wav');
        """)
        conn.execute("INSERT INTO albums VALUES (1, ?)", (spec,))
        conn.execute("INSERT INTO tracks VALUES (1, ?, 'mastering_revision', 3)", (spec,))
    result = _run_upgrade(path)
    assert result.returncode == 0, result.stderr
    with sqlite3.connect(path) as conn:
        assert json.loads(conn.execute("SELECT audio_specs FROM albums").fetchone()[0]) == {"source": json.loads(spec), "master": None}
        assert json.loads(conn.execute("SELECT audio_spec_overrides FROM tracks").fetchone()[0]) == {"source": json.loads(spec), "master": None}
        assert conn.execute("SELECT status, workflow_cycle FROM tracks").fetchone() == ('mastering_revision', 3)
        assert conn.execute("SELECT * FROM premaster_handoffs").fetchone() == (1, 'pending', 7)
        assert conn.execute("SELECT * FROM track_source_versions").fetchone() == (7, '/keep/source.wav', 'premaster')
        assert conn.execute("SELECT * FROM master_deliveries").fetchone() == (8, '/keep/master.wav')


def _sqlite_url(db_path: Path) -> str:
    return f"sqlite:///{db_path.as_posix()}"


def _run_alembic(db_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["AUDIO_MGMT_DATABASE_URL"] = _sqlite_url(db_path)
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=BACKEND_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _run_upgrade(db_path: Path) -> subprocess.CompletedProcess[str]:
    return _run_alembic(db_path, "upgrade", "head")


def _create_master_like_schema(db_path: Path, revision: str) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            f"""
            CREATE TABLE users (
                id INTEGER NOT NULL PRIMARY KEY,
                username VARCHAR(50) NOT NULL,
                display_name VARCHAR(100) NOT NULL,
                role VARCHAR(20) NOT NULL,
                avatar_color VARCHAR(7) NOT NULL,
                avatar_image VARCHAR(500),
                email VARCHAR(254),
                password VARCHAR(255),
                email_verified BOOLEAN NOT NULL DEFAULT 1,
                is_admin BOOLEAN NOT NULL DEFAULT 0,
                created_at DATETIME NOT NULL,
                feishu_contact VARCHAR(100),
                deleted_at DATETIME
            );
            INSERT INTO users (
                id,
                username,
                display_name,
                role,
                avatar_color,
                avatar_image,
                email,
                password,
                email_verified,
                is_admin,
                created_at,
                feishu_contact,
                deleted_at
            ) VALUES (
                1,
                'admin',
                'Admin',
                'member',
                '#123456',
                NULL,
                'admin@example.com',
                'pw',
                1,
                1,
                '2026-04-17 00:00:00',
                NULL,
                NULL
            );
            CREATE TABLE albums (id INTEGER NOT NULL PRIMARY KEY);
            INSERT INTO albums (id) VALUES (1);
            CREATE TABLE circles (id INTEGER NOT NULL PRIMARY KEY);
            INSERT INTO circles (id) VALUES (1);
            CREATE TABLE tracks (id INTEGER NOT NULL PRIMARY KEY);
            INSERT INTO tracks (id) VALUES (1);
            CREATE TABLE track_source_versions (
                id INTEGER NOT NULL PRIMARY KEY,
                file_path VARCHAR(500) NOT NULL
            );
            CREATE TABLE issues (
                id INTEGER NOT NULL PRIMARY KEY,
                track_id INTEGER NOT NULL,
                created_at DATETIME NOT NULL
            );
            CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL);
            INSERT INTO alembic_version (version_num) VALUES ('{revision}');
            """
        )
        conn.commit()
    finally:
        conn.close()


def _seed_half_applied_admin_migration(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            ALTER TABLE users ADD COLUMN admin_role VARCHAR(20) NOT NULL DEFAULT 'none';
            ALTER TABLE users ADD COLUMN suspended_at DATETIME;
            ALTER TABLE users ADD COLUMN suspension_reason TEXT;
            ALTER TABLE users ADD COLUMN session_version INTEGER NOT NULL DEFAULT 1;
            CREATE TABLE admin_audit_logs (
                id INTEGER NOT NULL PRIMARY KEY,
                actor_user_id INTEGER,
                action VARCHAR(100) NOT NULL,
                entity_type VARCHAR(50) NOT NULL,
                entity_id INTEGER,
                summary VARCHAR(500),
                reason TEXT,
                before_state TEXT,
                after_state TEXT,
                target_user_id INTEGER,
                album_id INTEGER,
                track_id INTEGER,
                circle_id INTEGER,
                created_at DATETIME NOT NULL,
                FOREIGN KEY(actor_user_id) REFERENCES users(id),
                FOREIGN KEY(album_id) REFERENCES albums(id),
                FOREIGN KEY(circle_id) REFERENCES circles(id),
                FOREIGN KEY(target_user_id) REFERENCES users(id),
                FOREIGN KEY(track_id) REFERENCES tracks(id)
            );
            CREATE INDEX ix_admin_audit_logs_id ON admin_audit_logs (id);
            CREATE INDEX ix_admin_audit_logs_actor_user_id ON admin_audit_logs (actor_user_id);
            """
        )
        conn.commit()
    finally:
        conn.close()


def _create_track_delete_integrity_schema(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            f"""
            CREATE TABLE users (
                id INTEGER NOT NULL PRIMARY KEY,
                created_at DATETIME NOT NULL
            );
            INSERT INTO users (id, created_at) VALUES (1, '2026-05-09 14:00:00');

            CREATE TABLE albums (
                id INTEGER NOT NULL PRIMARY KEY,
                created_at DATETIME NOT NULL
            );
            INSERT INTO albums (id, created_at) VALUES (1, '2026-05-09 14:00:00');

            CREATE TABLE tracks (
                id INTEGER NOT NULL PRIMARY KEY,
                created_at DATETIME NOT NULL
            );
            INSERT INTO tracks (id, created_at) VALUES (1, '2026-05-09 14:23:03');

            CREATE TABLE issues (
                id INTEGER NOT NULL PRIMARY KEY,
                track_id INTEGER NOT NULL,
                created_at DATETIME NOT NULL,
                FOREIGN KEY(track_id) REFERENCES tracks(id)
            );
            INSERT INTO issues (id, track_id, created_at)
            VALUES (1, 1, '2026-05-09 14:24:00');

            CREATE TABLE stage_assignments (
                id INTEGER NOT NULL PRIMARY KEY,
                track_id INTEGER NOT NULL,
                stage_id VARCHAR(50) NOT NULL,
                user_id INTEGER NOT NULL,
                status VARCHAR(20) NOT NULL,
                assigned_at DATETIME NOT NULL,
                completed_at DATETIME,
                decision VARCHAR(50),
                cancellation_reason VARCHAR(30),
                FOREIGN KEY(track_id) REFERENCES tracks(id) ON DELETE CASCADE,
                FOREIGN KEY(user_id) REFERENCES users(id)
            );
            INSERT INTO stage_assignments (
                id, track_id, stage_id, user_id, status, assigned_at, completed_at, decision, cancellation_reason
            ) VALUES
                (1, 1, 'peer_review', 1, 'completed', '2026-05-09 14:13:31', NULL, 'needs_revision', NULL),
                (2, 99, 'peer_review', 1, 'pending', '2026-05-09 14:29:14', NULL, NULL, NULL),
                (3, 1, 'peer_review', 1, 'completed', '2026-05-09 14:29:14', NULL, 'pass', NULL);

            CREATE TABLE track_playback_preferences (
                id INTEGER NOT NULL PRIMARY KEY,
                track_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                scope VARCHAR(32) NOT NULL,
                gain_db FLOAT NOT NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                FOREIGN KEY(track_id) REFERENCES tracks(id) ON DELETE CASCADE,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            INSERT INTO track_playback_preferences (
                id, track_id, user_id, scope, gain_db, created_at, updated_at
            ) VALUES
                (1, 1, 1, 'track', 0.0, '2026-05-09 14:20:00', '2026-05-09 14:20:00'),
                (2, 99, 1, 'track', 0.0, '2026-05-09 14:29:14', '2026-05-09 14:29:14'),
                (3, 1, 1, 'track', 0.0, '2026-05-09 14:29:14', '2026-05-09 14:29:14');

            CREATE TABLE notifications (
                id INTEGER NOT NULL PRIMARY KEY,
                user_id INTEGER NOT NULL,
                type VARCHAR(50) NOT NULL,
                title VARCHAR(200) NOT NULL,
                body TEXT NOT NULL,
                related_track_id INTEGER,
                related_issue_id INTEGER,
                is_read BOOLEAN NOT NULL,
                created_at DATETIME NOT NULL,
                related_album_id INTEGER,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY(related_track_id) REFERENCES tracks(id) ON DELETE SET NULL,
                FOREIGN KEY(related_issue_id) REFERENCES issues(id) ON DELETE SET NULL,
                FOREIGN KEY(related_album_id) REFERENCES albums(id) ON DELETE SET NULL
            );
            INSERT INTO notifications (
                id, user_id, type, title, body, related_track_id, related_issue_id, is_read, created_at, related_album_id
            ) VALUES
                (1, 1, 'track', 'stale track', '', 1, NULL, 0, '2026-05-09 14:20:00', NULL),
                (2, 1, 'track', 'missing track', '', 99, NULL, 0, '2026-05-09 14:29:14', NULL),
                (3, 1, 'issue', 'missing issue', '', NULL, 99, 0, '2026-05-09 14:29:14', NULL),
                (4, 1, 'issue', 'stale issue', '', NULL, 1, 0, '2026-05-09 14:23:30', NULL),
                (5, 1, 'issue', 'valid issue', '', NULL, 1, 0, '2026-05-09 14:25:00', NULL),
                (6, 1, 'album', 'missing album', '', NULL, NULL, 0, '2026-05-09 14:29:14', 99),
                (7, 1, 'album', 'stale album', '', NULL, NULL, 0, '2026-05-09 13:59:00', 1),
                (8, 1, 'album', 'valid album', '', NULL, NULL, 0, '2026-05-09 14:05:00', 1);

            CREATE TABLE admin_audit_logs (
                id INTEGER NOT NULL PRIMARY KEY,
                action VARCHAR(100) NOT NULL,
                track_id INTEGER,
                entity_id INTEGER,
                created_at DATETIME NOT NULL,
                FOREIGN KEY(track_id) REFERENCES tracks(id)
            );
            INSERT INTO admin_audit_logs (id, action, track_id, entity_id, created_at)
            VALUES
                (1, 'track_deleted', 1, 1, '2026-05-09 14:15:06'),
                (2, 'track_force_status', 1, 1, '2026-05-09 14:20:00'),
                (3, 'track_force_status', 99, 99, '2026-05-09 14:29:14'),
                (4, 'track_force_status', 1, 1, '2026-05-09 14:30:00');

            CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL);
            INSERT INTO alembic_version (version_num) VALUES ('{PRE_TRACK_DELETE_INTEGRITY_REVISION}');
            """
        )
        conn.commit()
    finally:
        conn.close()


def _create_pre_track_composers_schema(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE users (
                id INTEGER NOT NULL PRIMARY KEY,
                created_at DATETIME NOT NULL
            );
            INSERT INTO users (id, created_at) VALUES
                (1, '2026-06-07 00:00:00'),
                (2, '2026-06-07 00:00:00');

            CREATE TABLE tracks (
                id INTEGER NOT NULL PRIMARY KEY,
                submitter_id INTEGER,
                proxy_uploader_id INTEGER,
                external_submitter_name VARCHAR(100),
                FOREIGN KEY(submitter_id) REFERENCES users(id)
            );
            INSERT INTO tracks (id, submitter_id, proxy_uploader_id, external_submitter_name) VALUES
                (1, 1, NULL, NULL),
                (2, NULL, NULL, NULL),
                (3, 2, NULL, NULL),
                (4, 1, 1, 'Offline Composer');

            CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL);
            INSERT INTO alembic_version (version_num) VALUES ('t6u7v8w9x0y1');
            """
        )
        conn.commit()
    finally:
        conn.close()


def _create_duplicate_active_assignment_schema(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            f"""
            CREATE TABLE users (
                id INTEGER NOT NULL PRIMARY KEY,
                created_at DATETIME NOT NULL
            );
            INSERT INTO users (id, created_at) VALUES
                (1, '2026-05-11 00:00:00'),
                (2, '2026-05-11 00:00:00');

            CREATE TABLE tracks (
                id INTEGER NOT NULL PRIMARY KEY,
                created_at DATETIME NOT NULL
            );
            INSERT INTO tracks (id, created_at) VALUES (1, '2026-05-11 01:00:00');

            CREATE TABLE stage_assignments (
                id INTEGER NOT NULL PRIMARY KEY,
                track_id INTEGER NOT NULL,
                stage_id VARCHAR(50) NOT NULL,
                user_id INTEGER NOT NULL,
                status VARCHAR(20) NOT NULL,
                assigned_at DATETIME NOT NULL,
                completed_at DATETIME,
                decision VARCHAR(50),
                cancellation_reason VARCHAR(30),
                FOREIGN KEY(track_id) REFERENCES tracks(id) ON DELETE CASCADE,
                FOREIGN KEY(user_id) REFERENCES users(id)
            );
            INSERT INTO stage_assignments (
                id, track_id, stage_id, user_id, status, assigned_at, completed_at, decision, cancellation_reason
            ) VALUES
                (1, 1, 'peer_review', 1, 'completed', '2026-05-11 02:00:00', '2026-05-11 02:05:00', 'pass', NULL),
                (2, 1, 'peer_review', 1, 'completed', '2026-05-11 03:00:00', '2026-05-11 03:05:00', 'pass', NULL),
                (3, 1, 'peer_review', 2, 'completed', '2026-05-11 04:00:00', '2026-05-11 04:05:00', 'pass', NULL),
                (4, 1, 'peer_review', 2, 'pending', '2026-05-11 05:00:00', NULL, NULL, NULL),
                (5, 1, 'peer_review', 2, 'completed', '2026-05-11 06:00:00', '2026-05-11 06:05:00', 'pass', NULL),
                (6, 1, 'peer_review', 1, 'cancelled', '2026-05-11 07:00:00', NULL, NULL, 'reassigned');

            CREATE TABLE issues (
                id INTEGER NOT NULL PRIMARY KEY,
                track_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                FOREIGN KEY(track_id) REFERENCES tracks(id)
            );
            CREATE TABLE comments (
                id INTEGER NOT NULL PRIMARY KEY,
                issue_id INTEGER NOT NULL,
                content TEXT NOT NULL,
                FOREIGN KEY(issue_id) REFERENCES issues(id)
            );
            CREATE TABLE issue_images (
                id INTEGER NOT NULL PRIMARY KEY,
                issue_id INTEGER NOT NULL,
                file_path TEXT NOT NULL,
                FOREIGN KEY(issue_id) REFERENCES issues(id)
            );
            CREATE TABLE issue_audios (
                id INTEGER NOT NULL PRIMARY KEY,
                issue_id INTEGER NOT NULL,
                file_path TEXT NOT NULL,
                FOREIGN KEY(issue_id) REFERENCES issues(id)
            );
            INSERT INTO issues (id, track_id, title) VALUES (1, 1, 'Keep issue');
            INSERT INTO comments (id, issue_id, content) VALUES (1, 1, 'Keep comment');
            INSERT INTO issue_images (id, issue_id, file_path) VALUES (1, 1, 'image.png');
            INSERT INTO issue_audios (id, issue_id, file_path) VALUES (1, 1, 'audio.wav');

            CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL);
            INSERT INTO alembic_version (version_num) VALUES ('{PRE_ASSIGNMENT_DEDUPE_REVISION}');
            """
        )
        conn.commit()
    finally:
        conn.close()


def _assert_upgrade_succeeded(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        version = conn.execute("SELECT version_num FROM alembic_version").fetchone()
        assert version == (HEAD_REVISION,)

        admin_role, session_version = conn.execute(
            "SELECT admin_role, session_version FROM users WHERE id = 1"
        ).fetchone()
        assert admin_role == "superadmin"
        assert session_version == 1

        table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'admin_audit_logs'"
        ).fetchone()
        assert table == ("admin_audit_logs",)
        album_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(albums)").fetchall()
        }
        circle_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(circles)").fetchall()
        }
        assert "checklist_enabled" not in album_columns
        assert "checklist_template" not in album_columns
        assert "quick_followup_enabled" in album_columns
        assert "premaster_spec" in album_columns
        assert "default_checklist_enabled" not in circle_columns
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'checklist_items'"
        ).fetchone() is None
        track_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(tracks)").fetchall()
        }
        assert "premaster_spec_override" in track_columns
        source_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(track_source_versions)").fetchall()
        }
        delivery_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(master_deliveries)").fetchall()
        }
        analysis_columns = {
            "audio_analysis_status",
            "audio_analysis",
            "audio_analysis_error",
            "audio_analysis_attempts",
            "audio_analysis_started_at",
            "audio_analyzed_at",
        }
        assert {"purpose", *analysis_columns}.issubset(source_columns)
        if delivery_columns:
            assert analysis_columns.issubset(delivery_columns)
        premaster_handoff_table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'premaster_handoffs'"
        ).fetchone()
        assert premaster_handoff_table == ("premaster_handoffs",)
        source_followup_table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'source_followup_requests'"
        ).fetchone()
        assert source_followup_table == ("source_followup_requests",)
        album_invite_codes_table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'album_invite_codes'"
        ).fetchone()
        assert album_invite_codes_table == ("album_invite_codes",)
        album_invite_code_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(album_invite_codes)").fetchall()
        }
        assert {
            "id",
            "album_id",
            "code",
            "role",
            "join_circle",
            "created_by",
            "expires_at",
            "is_active",
            "created_at",
        }.issubset(album_invite_code_columns)
        album_invite_indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'album_invite_codes'"
            ).fetchall()
        }
        assert {
            "ix_album_invite_codes_album_id",
            "ix_album_invite_codes_code",
        }.issubset(album_invite_indexes)
        source_followup_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(source_followup_requests)").fetchall()
        }
        assert {
            "track_id",
            "requested_by_id",
            "applied_source_version_id",
            "previous_status",
            "staged_file_path",
            "staged_storage_backend",
        }.issubset(source_followup_columns)
        discussion_audio_table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'track_discussion_audios'"
        ).fetchone()
        if discussion_audio_table:
            discussion_audio_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(track_discussion_audios)").fetchall()
            }
            assert "storage_backend" in discussion_audio_columns

        index_names = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'admin_audit_logs'"
            ).fetchall()
        }
        assert {
            "ix_admin_audit_logs_id",
            "ix_admin_audit_logs_actor_user_id",
            "ix_admin_audit_logs_action",
            "ix_admin_audit_logs_album_id",
            "ix_admin_audit_logs_circle_id",
            "ix_admin_audit_logs_created_at",
            "ix_admin_audit_logs_entity_id",
            "ix_admin_audit_logs_entity_type",
            "ix_admin_audit_logs_target_user_id",
            "ix_admin_audit_logs_track_id",
        }.issubset(index_names)
    finally:
        conn.close()


def test_sqlite_upgrade_from_master_head_to_dev_head_succeeds(tmp_path: Path) -> None:
    db_path = tmp_path / "master-to-dev.db"
    _create_master_like_schema(db_path, PRE_ADMIN_GOVERNANCE_REVISION)

    result = _run_upgrade(db_path)

    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    _assert_upgrade_succeeded(db_path)


def test_sqlite_upgrade_recovers_from_half_applied_admin_governance_migration(tmp_path: Path) -> None:
    db_path = tmp_path / "half-applied-admin-governance.db"
    _create_master_like_schema(db_path, PRE_AUDIT_LOG_REVISION)
    _seed_half_applied_admin_migration(db_path)

    result = _run_upgrade(db_path)

    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    _assert_upgrade_succeeded(db_path)


def test_track_delete_integrity_migration_cleans_stale_links(tmp_path: Path) -> None:
    db_path = tmp_path / "track-delete-integrity.db"
    _create_track_delete_integrity_schema(db_path)

    result = _run_upgrade(db_path)

    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (
            HEAD_REVISION,
        )
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("SELECT id FROM stage_assignments ORDER BY id").fetchall() == [
            (3,)
        ]
        assert conn.execute(
            "SELECT id FROM track_playback_preferences ORDER BY id"
        ).fetchall() == [(3,)]
        assert conn.execute(
            """
            SELECT id, related_track_id, related_issue_id, related_album_id
            FROM notifications
            ORDER BY id
            """
        ).fetchall() == [
            (1, None, None, None),
            (2, None, None, None),
            (3, None, None, None),
            (4, None, None, None),
            (5, None, 1, None),
            (6, None, None, None),
            (7, None, None, None),
            (8, None, None, 1),
        ]
        assert conn.execute(
            "SELECT id, track_id FROM admin_audit_logs ORDER BY id"
        ).fetchall() == [
            (1, None),
            (2, None),
            (3, None),
            (4, 1),
        ]
    finally:
        conn.close()


def test_track_composer_migration_backfills_primary_submitters(tmp_path: Path) -> None:
    db_path = tmp_path / "track-composers.db"
    _create_pre_track_composers_schema(db_path)

    result = _run_upgrade(db_path)

    assert result.returncode == 0, result.stderr
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (
            HEAD_REVISION,
        )
        assert conn.execute(
            """
            SELECT track_id, user_id
            FROM track_composers
            ORDER BY track_id, user_id
            """
        ).fetchall() == [(1, 1), (3, 2)]
        assert conn.execute(
            """
            SELECT track_id, name, sort_order
            FROM track_external_composers
            ORDER BY track_id, sort_order
            """
        ).fetchall() == [(4, "Offline Composer", 0)]
        assert conn.execute("PRAGMA index_list('track_external_composers')").fetchall()
        assert conn.execute("PRAGMA index_list('track_composers')").fetchall()
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        conn.close()

def test_active_assignment_dedupe_migration_cleans_duplicates_and_preserves_issues(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "active-assignment-dedupe.db"
    _create_duplicate_active_assignment_schema(db_path)

    result = _run_upgrade(db_path)

    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (
            HEAD_REVISION,
        )
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute(
            """
            SELECT id, user_id, status, cancellation_reason
            FROM stage_assignments
            ORDER BY id
            """
        ).fetchall() == [
            (1, 1, "cancelled", "superseded"),
            (2, 1, "completed", None),
            (3, 2, "cancelled", "superseded"),
            (4, 2, "pending", None),
            (5, 2, "cancelled", "superseded"),
            (6, 1, "cancelled", "reassigned"),
        ]
        assert conn.execute(
            """
            SELECT track_id, stage_id, user_id, COUNT(*)
            FROM stage_assignments
            WHERE status IN ('pending', 'completed')
            GROUP BY track_id, stage_id, user_id
            HAVING COUNT(*) > 1
            """
        ).fetchall() == []
        assert conn.execute("SELECT * FROM issues").fetchall() == [
            (1, 1, "Keep issue"),
        ]
        assert conn.execute("SELECT * FROM comments").fetchall() == [
            (1, 1, "Keep comment"),
        ]
        assert conn.execute("SELECT * FROM issue_images").fetchall() == [
            (1, 1, "image.png"),
        ]
        assert conn.execute("SELECT * FROM issue_audios").fetchall() == [
            (1, 1, "audio.wav"),
        ]

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO stage_assignments (
                    track_id, stage_id, user_id, status, assigned_at
                ) VALUES (1, 'peer_review', 1, 'pending', '2026-05-11 08:00:00')
                """
            )
    finally:
        conn.close()


def test_drop_peer_review_checklist_upgrade_and_downgrade_restores_schema(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "checklist-downgrade.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE users (id INTEGER NOT NULL PRIMARY KEY);
            INSERT INTO users (id) VALUES (1);
            CREATE TABLE circles (
                id INTEGER NOT NULL PRIMARY KEY,
                default_checklist_enabled BOOLEAN NOT NULL DEFAULT 0
            );
            INSERT INTO circles (id, default_checklist_enabled) VALUES (1, 1);
            CREATE TABLE albums (
                id INTEGER NOT NULL PRIMARY KEY,
                checklist_enabled BOOLEAN NOT NULL DEFAULT 0,
                checklist_template TEXT
            );
            INSERT INTO albums (id, checklist_enabled, checklist_template)
            VALUES (1, 1, '["Mix"]');
            CREATE TABLE tracks (id INTEGER NOT NULL PRIMARY KEY);
            INSERT INTO tracks (id) VALUES (1);
            CREATE TABLE track_source_versions (id INTEGER NOT NULL PRIMARY KEY);
            INSERT INTO track_source_versions (id) VALUES (1);
            CREATE TABLE checklist_items (
                id INTEGER NOT NULL PRIMARY KEY,
                track_id INTEGER NOT NULL REFERENCES tracks(id),
                reviewer_id INTEGER NOT NULL REFERENCES users(id),
                workflow_cycle INTEGER NOT NULL DEFAULT 1,
                source_version_id INTEGER REFERENCES track_source_versions(id),
                label VARCHAR(100) NOT NULL,
                passed BOOLEAN NOT NULL,
                note TEXT,
                created_at DATETIME NOT NULL
            );
            CREATE INDEX ix_checklist_items_id ON checklist_items (id);
            INSERT INTO checklist_items (
                id, track_id, reviewer_id, workflow_cycle, source_version_id,
                label, passed, note, created_at
            ) VALUES (1, 1, 1, 1, 1, 'Mix', 1, NULL, '2026-11-27 00:00:00');
            CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL);
            INSERT INTO alembic_version (version_num) VALUES ('merge20260919');
            """
        )
        conn.commit()
    finally:
        conn.close()

    up = _run_alembic(db_path, "upgrade", "a1b2c3d4e5f7")
    assert up.returncode == 0, f"{up.stdout}\n{up.stderr}"

    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "a1b2c3d4e5f7",
        )
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'checklist_items'"
        ).fetchone() is None
    finally:
        conn.close()

    down = _run_alembic(db_path, "downgrade", "merge20260919")
    assert down.returncode == 0, f"{down.stdout}\n{down.stderr}"

    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "merge20260919",
        )
        columns = {
            row[1]: {"type": row[2], "notnull": row[3], "default": row[4]}
            for row in conn.execute("PRAGMA table_info(checklist_items)").fetchall()
        }
        assert "created_at" in columns
        assert columns["created_at"]["notnull"] == 1
        assert columns["created_at"]["default"] == "CURRENT_TIMESTAMP"

        index_names = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'checklist_items'"
            ).fetchall()
        }
        assert "ix_checklist_items_id" in index_names
        assert "ix_checklist_items_track_id" in index_names
        assert "ix_checklist_items_source_version_id" in index_names

        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(
            """
            INSERT INTO checklist_items (track_id, reviewer_id, label, passed)
            VALUES (1, 1, 'Levels', 1)
            """
        )
        created_at = conn.execute(
            "SELECT created_at FROM checklist_items WHERE label = 'Levels'"
        ).fetchone()[0]
        assert created_at is not None
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        conn.close()


def test_alembic_env_sets_sqlite_busy_timeout(tmp_path: Path) -> None:
    db_path = tmp_path / "busy-timeout.db"
    script = """
import sqlalchemy as sa
from alembic import command, context
from alembic.config import Config

observed = []
orig_configure = context.configure

def spy_configure(*args, **kwargs):
    conn = kwargs.get("connection")
    if conn is not None:
        observed.append(conn.execute(sa.text("PRAGMA busy_timeout")).scalar())
    return orig_configure(*args, **kwargs)

context.configure = spy_configure
cfg = Config("alembic.ini")
command.current(cfg)
assert observed == [15000], f"Expected busy_timeout=15000, got {observed}"
"""
    env = os.environ.copy()
    env["AUDIO_MGMT_DATABASE_URL"] = _sqlite_url(db_path)
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=BACKEND_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
