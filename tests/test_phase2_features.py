import copy
import io
import json
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import pytest

from app.models.album_member import AlbumMember
from app.models.circle import Circle, CircleInviteCode, CircleMember
from app.models.stage_assignment import StageAssignment, StageAssignmentStatus
from app.models.track import TrackStatus
from app.routers import albums as albums_router
from app.workflow_defaults import DEFAULT_WORKFLOW_CONFIG


def test_circle_invite_preview_auto_add_and_sync(client, db_session, factory, auth_headers):
    producer = factory.user(role="producer", display_name="Producer A")
    new_member = factory.user(role="member", display_name="New Composer")
    existing_member = factory.user(role="member", display_name="Existing Member")
    me = factory.user(role="mastering_engineer")

    circle = Circle(name="Back Kitchen", description="Doujin sound circle", created_by=producer.id)
    db_session.add(circle)
    db_session.flush()
    db_session.add_all([
        CircleMember(circle_id=circle.id, user_id=producer.id, role="owner"),
        CircleMember(circle_id=circle.id, user_id=existing_member.id, role="member"),
        CircleMember(circle_id=circle.id, user_id=me.id, role="mastering_engineer"),
    ])
    db_session.commit()

    # Create an album with auto_add_circle_members=True
    album_auto = factory.album(producer=producer, mastering_engineer=me, members=[])
    album_auto.circle_id = circle.id
    album_auto.auto_add_circle_members = True
    # Create an album without auto_add_circle_members
    album_manual = factory.album(producer=producer, mastering_engineer=me, members=[])
    album_manual.circle_id = circle.id
    album_manual.auto_add_circle_members = False
    db_session.commit()

    invite = CircleInviteCode(
        circle_id=circle.id,
        code="JOIN1234",
        role="member",
        created_by=producer.id,
        expires_at=datetime.now(timezone.utc) + timedelta(days=7),
        is_active=True,
    )
    db_session.add(invite)
    db_session.commit()

    # Public preview requires no auth
    preview = client.get("/api/circles/invite-preview/JOIN1234")
    assert preview.status_code == 200
    pdata = preview.json()
    assert pdata["circle_name"] == "Back Kitchen"
    assert pdata["role"] == "member"
    assert pdata["member_count"] == 3

    # Unknown code -> 404
    assert client.get("/api/circles/invite-preview/UNKNOWN").status_code == 404

    # Joining circle auto-adds to album_auto, NOT album_manual
    joined = client.post(
        "/api/circles/join",
        headers=auth_headers(new_member),
        json={"code": "JOIN1234"},
    )
    assert joined.status_code == 200

    auto_member_ids = {
        m.user_id
        for m in db_session.query(AlbumMember).filter_by(album_id=album_auto.id).all()
    }
    manual_member_ids = {
        m.user_id
        for m in db_session.query(AlbumMember).filter_by(album_id=album_manual.id).all()
    }
    assert new_member.id in auto_member_ids
    assert new_member.id not in manual_member_ids

    # One-click sync adds all missing circle members to album_manual
    synced = client.post(
        f"/api/albums/{album_manual.id}/members/sync-circle",
        headers=auth_headers(producer),
    )
    assert synced.status_code == 200
    sdata = synced.json()
    assert sdata["added_count"] >= 2
    synced_ids = {m["user_id"] for m in sdata["album"]["members"]}
    assert {producer.id, existing_member.id, new_member.id, me.id}.issubset(synced_ids)


def test_workflow_presets_endpoint(client, factory, auth_headers):
    producer = factory.user(role="producer")
    res = client.get("/api/workflow/presets", headers=auth_headers(producer))
    assert res.status_code == 200
    presets = res.json()
    ids = [p["id"] for p in presets]
    assert ids == ["standard", "producer_direct_mastering", "peer_only"]
    for preset in presets:
        assert preset["workflow_config"]["version"] == 2
        assert len(preset["workflow_config"]["steps"]) >= 3


def test_mastering_batch_source_export(client, db_session, factory, auth_headers):
    producer = factory.user(role="producer")
    member = factory.user(role="member")
    me = factory.user(role="mastering_engineer")
    album = factory.album(producer=producer, mastering_engineer=me, members=[member])
    t1 = factory.track(album=album, submitter=member, status="mastering")
    t1.title = "Track One"
    t1.track_number = 1
    t2 = factory.track(album=album, submitter=member, status="peer_review")
    t2.title = "Track Two"
    t2.track_number = 2
    db_session.commit()

    # Member cannot export
    assert client.get(
        f"/api/albums/{album.id}/export-sources/stream",
        headers=auth_headers(member),
    ).status_code == 403

    # Mastering engineer can export default mastering-stage tracks
    stream_res = client.get(
        f"/api/albums/{album.id}/export-sources/stream",
        headers=auth_headers(me),
    )
    assert stream_res.status_code == 200
    events = [
        json.loads(line[6:])
        for line in stream_res.text.splitlines()
        if line.startswith("data: ")
    ]
    complete = next(e for e in events if e["type"] == "complete")
    assert complete["processed"] == 1

    dl_res = client.get(
        f"/api/albums/{album.id}/export/download/{complete['download_id']}",
        headers=auth_headers(me),
    )
    assert dl_res.status_code == 200
    with zipfile.ZipFile(io.BytesIO(dl_res.content)) as zf:
        names = zf.namelist()
        assert "01_Track One_v1.wav" in names
        assert "manifest.json" in names
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert manifest["kind"] == "sources"
        assert len(manifest["tracks"]) == 1


def test_producer_blockers_grouped_by_person(client, db_session, factory, auth_headers):
    producer = factory.user(role="producer", display_name="Kira")
    composer = factory.user(role="member", display_name="Nova")
    reviewer = factory.user(role="member", display_name="Sora")
    me = factory.user(role="mastering_engineer", display_name="Echo")
    album = factory.album(producer=producer, mastering_engineer=me, members=[composer, reviewer])

    t_rev = factory.track(album=album, submitter=composer, status="peer_revision")
    t_rev.title = "Needs Rev"
    t_peer = factory.track(album=album, submitter=composer, status="peer_review")
    t_peer.title = "Needs Peer"
    t_master = factory.track(album=album, submitter=composer, status="mastering")
    t_master.title = "Needs Master"
    db_session.add(
        StageAssignment(
            track_id=t_peer.id,
            stage_id="peer_review",
            user_id=reviewer.id,
            status=StageAssignmentStatus.PENDING,
        )
    )
    db_session.commit()

    res = client.get("/api/albums/blockers", headers=auth_headers(producer))
    assert res.status_code == 200
    groups = {g["user_id"]: g for g in res.json()}
    assert composer.id in groups
    assert groups[composer.id]["items"][0]["track_id"] == t_rev.id
    assert groups[composer.id]["items"][0]["reason_key"] == "revision"
    assert reviewer.id in groups
    assert groups[reviewer.id]["items"][0]["track_id"] == t_peer.id
    assert groups[reviewer.id]["items"][0]["reason_key"] == "peer_review"
    assert me.id in groups
    assert groups[me.id]["items"][0]["track_id"] == t_master.id
    assert groups[me.id]["items"][0]["reason_key"] == "mastering"
    assert groups[composer.id]["last_reminded_at"] is None

    # Producer can nudge a platform member once, then hits 429 cooldown
    remind_ok = client.post(
        "/api/albums/blockers/remind",
        headers=auth_headers(producer),
        json={"user_id": composer.id},
    )
    assert remind_ok.status_code == 200
    assert remind_ok.json()["reminded"] is True
    assert remind_ok.json()["track_count"] == 1

    # Second nudge within cooldown returns 429
    remind_cooldown = client.post(
        "/api/albums/blockers/remind",
        headers=auth_headers(producer),
        json={"user_id": composer.id},
    )
    assert remind_cooldown.status_code == 429

    # Blockers response now exposes last_reminded_at
    after_res = client.get("/api/albums/blockers", headers=auth_headers(producer))
    after_groups = {g["user_id"]: g for g in after_res.json()}
    assert after_groups[composer.id]["last_reminded_at"] is not None


def test_multi_reviewer_auto_settles_without_group_finalization(client, db_session, factory, auth_headers):
    producer = factory.user(role="producer")
    composer = factory.user(role="member")
    r1 = factory.user(role="member")
    r2 = factory.user(role="member")
    me = factory.user(role="mastering_engineer")

    wf = copy.deepcopy(DEFAULT_WORKFLOW_CONFIG)
    for step in wf["steps"]:
        if step["id"] == "peer_review":
            step["required_reviewer_count"] = 2
            step["assignment_mode"] = "manual"

    album = factory.album(producer=producer, mastering_engineer=me, members=[composer, r1, r2], workflow_config=wf)

    # Case 1: Both pass -> automatically advances to producer_gate
    t_pass = factory.track(album=album, submitter=composer, status="peer_review")
    db_session.add_all([
        StageAssignment(track_id=t_pass.id, stage_id="peer_review", user_id=r1.id, status=StageAssignmentStatus.PENDING),
        StageAssignment(track_id=t_pass.id, stage_id="peer_review", user_id=r2.id, status=StageAssignmentStatus.PENDING),
    ])
    db_session.commit()

    res1 = client.post(
        f"/api/tracks/{t_pass.id}/workflow/transition",
        headers=auth_headers(r1),
        json={"decision": "pass"},
    )
    assert res1.status_code == 200
    assert res1.json()["status"] == "peer_review"
    assert res1.json()["review_state"]["requires_group_finalization"] is False

    res2 = client.post(
        f"/api/tracks/{t_pass.id}/workflow/transition",
        headers=auth_headers(r2),
        json={"decision": "pass"},
    )
    assert res2.status_code == 200
    assert res2.json()["status"] == "producer_gate"

    # Case 2: One passes, one requests revision -> automatically routes to peer_revision
    t_rev = factory.track(album=album, submitter=composer, status="peer_review")
    db_session.add_all([
        StageAssignment(track_id=t_rev.id, stage_id="peer_review", user_id=r1.id, status=StageAssignmentStatus.PENDING),
        StageAssignment(track_id=t_rev.id, stage_id="peer_review", user_id=r2.id, status=StageAssignmentStatus.PENDING),
    ])
    db_session.commit()

    r_rev1 = client.post(
        f"/api/tracks/{t_rev.id}/workflow/transition",
        headers=auth_headers(r1),
        json={"decision": "needs_revision"},
    )
    assert r_rev1.status_code == 200
    assert r_rev1.json()["status"] == "peer_review"

    r_rev2 = client.post(
        f"/api/tracks/{t_rev.id}/workflow/transition",
        headers=auth_headers(r2),
        json={"decision": "pass"},
    )
    assert r_rev2.status_code == 200
    assert r_rev2.json()["status"] == "peer_revision"


def test_export_download_cjk_and_header_injection_safe(
    client, db_session, factory, auth_headers, tmp_path, monkeypatch
):
    producer = factory.user(role="producer")
    member = factory.user(role="member")
    me = factory.user(role="mastering_engineer")

    # 1. CJK album title source export -> 200, valid RFC 5987 header, ZIP readable, temp file cleaned up
    cjk_album = factory.album(
        producer=producer,
        mastering_engineer=me,
        members=[member],
        title="东方红魔乡",
    )
    t_cjk = factory.track(album=cjk_album, submitter=member, status="mastering")
    t_cjk.title = "红魔馆"
    t_cjk.track_number = 1
    db_session.commit()

    stream_res = client.get(
        f"/api/albums/{cjk_album.id}/export-sources/stream",
        headers=auth_headers(me),
    )
    assert stream_res.status_code == 200
    events = [
        json.loads(line[6:])
        for line in stream_res.text.splitlines()
        if line.startswith("data: ")
    ]
    complete = next(e for e in events if e["type"] == "complete")
    download_id = complete["download_id"]

    with albums_router._export_temp_store_lock:
        artifact = albums_router._export_temp_store[download_id]
    tmp_zip = Path(artifact.file_path)
    assert tmp_zip.name == f"export_{download_id}.zip"
    assert "东方红魔乡" not in tmp_zip.name
    assert tmp_zip.exists()

    dl_res = client.get(
        f"/api/albums/{cjk_album.id}/export/download/{download_id}",
        headers=auth_headers(me),
    )
    assert dl_res.status_code == 200
    cd = dl_res.headers["content-disposition"]
    cd.encode("ascii")
    assert f'filename="album_{cjk_album.id}_sources.zip"' in cd
    assert f"filename*=UTF-8''{quote('东方红魔乡_sources.zip', safe='')}" in cd
    with zipfile.ZipFile(io.BytesIO(dl_res.content)) as zf:
        assert "01_红魔馆_v1.wav" in zf.namelist()
        assert zf.getinfo("01_红魔馆_v1.wav").compress_type == zipfile.ZIP_STORED
        assert zf.getinfo("manifest.json").compress_type == zipfile.ZIP_DEFLATED
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert manifest["album"] == "东方红魔乡"
    assert not tmp_zip.exists()

    # 2. Quote/semicolon/CRLF/slash title master export -> sanitized RFC 5987 header & cleanup
    tricky_album = factory.album(
        producer=producer,
        mastering_engineer=me,
        members=[member],
        title='东方"红魔乡";\r\n/\\Album',
    )
    t_master = factory.track(album=tricky_album, submitter=member, status=TrackStatus.COMPLETED)
    t_master.title = "Finale"
    t_master.track_number = 1
    factory.master_delivery(track=t_master, uploaded_by=me)
    db_session.commit()

    master_stream = client.get(
        f"/api/albums/{tricky_album.id}/export/stream",
        headers=auth_headers(producer),
    )
    assert master_stream.status_code == 200
    master_events = [
        json.loads(line[6:])
        for line in master_stream.text.splitlines()
        if line.startswith("data: ")
    ]
    master_complete = next(e for e in master_events if e["type"] == "complete")
    master_dl_id = master_complete["download_id"]
    with albums_router._export_temp_store_lock:
        master_artifact = albums_router._export_temp_store[master_dl_id]
    master_tmp = Path(master_artifact.file_path)
    assert master_tmp.name == f"export_{master_dl_id}.zip"

    master_dl = client.get(
        f"/api/albums/{tricky_album.id}/export/download/{master_dl_id}",
        headers=auth_headers(producer),
    )
    assert master_dl.status_code == 200
    master_cd = master_dl.headers["content-disposition"]
    master_cd.encode("ascii")
    assert "\r" not in master_cd and "\n" not in master_cd
    assert master_cd.count('"') == 2
    assert 'filename="Album.zip"' in master_cd
    assert f"filename*=UTF-8''{quote('东方红魔乡Album.zip', safe='')}" in master_cd
    with zipfile.ZipFile(io.BytesIO(master_dl.content)) as zf:
        assert "manifest.json" in zf.namelist()
        assert zf.getinfo("manifest.json").compress_type == zipfile.ZIP_DEFLATED
    assert not master_tmp.exists()

    # 3. Exception before StreamingResponse returns still unlinks the temp ZIP (no leak)
    leaked_candidate = tmp_path / "export_leak_guard.zip"
    leaked_candidate.write_bytes(b"zip-bytes")
    leak_id = "leak-guard-test"
    with albums_router._export_temp_store_lock:
        albums_router._export_temp_store[leak_id] = albums_router.ExportArtifact(
            album_id=cjk_album.id,
            file_path=str(leaked_candidate),
            created_at=time.time(),
        )
    monkeypatch.setattr(
        albums_router,
        "_build_export_content_disposition",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    with pytest.raises(RuntimeError, match="boom"):
        client.get(
            f"/api/albums/{cjk_album.id}/export/download/{leak_id}",
            headers=auth_headers(producer),
        )
    assert not leaked_candidate.exists()


def test_blockers_external_composer_custom_assignees_followup_and_first_revision(
    client, db_session, factory, auth_headers
):
    producer = factory.user(role="producer", display_name="Producer Kira")
    composer = factory.user(role="member", display_name="Composer Nova")
    me = factory.user(role="mastering_engineer", display_name="Engineer Echo")
    custom_approver = factory.user(role="member", display_name="Custom Approver")
    custom_deliverer = factory.user(role="member", display_name="Custom Deliverer")
    reviewer_rev = factory.user(role="member", display_name="Reviewer Rev")
    reviewer_pass = factory.user(role="member", display_name="Reviewer Pass")
    peer_rev_user = factory.user(role="member", display_name="Assigned Peer")

    wf = copy.deepcopy(DEFAULT_WORKFLOW_CONFIG)
    for step in wf["steps"]:
        if step["id"] == "intake":
            step["assignee_user_id"] = custom_approver.id
        elif step["id"] == "peer_review":
            step["revision_decision_policy"] = "first_revision_request"
            step["required_reviewer_count"] = 2
            step["assignment_mode"] = "manual"
        elif step["id"] == "producer_gate":
            step["assignee_role"] = "submitter"
        elif step["id"] == "producer_revision":
            step["assignee_role"] = "peer_reviewer"
        elif step["id"] == "mastering":
            step["assignee_role"] = f"member:{custom_deliverer.id}"

    album = factory.album(
        producer=producer,
        mastering_engineer=me,
        members=[
            composer,
            custom_approver,
            custom_deliverer,
            reviewer_rev,
            reviewer_pass,
            peer_rev_user,
        ],
        workflow_config=wf,
    )

    # 1. External composer proxy submission in peer_revision -> external blocker, NOT producer
    t_ext = factory.track(
        album=album,
        submitter=producer,
        status="peer_revision",
        external_composers=["Guest Composer"],
        include_submitter_composer=False,
    )
    t_ext.title = "External Track"

    # 2. Approval step with custom assignee_user_id -> attributed to custom_approver (not unassigned)
    t_custom_app = factory.track(album=album, submitter=composer, status="intake")
    t_custom_app.title = "Custom Approval Track"

    # 3. Delivery step with assignee_role="member:<id>" -> attributed to custom_deliverer
    t_custom_del = factory.track(album=album, submitter=composer, status="mastering")
    t_custom_del.title = "Custom Delivery Track"

    # 4. Approval step with assignee_role="submitter" -> calls _add_composer_blockers (external composer)
    t_role_sub = factory.track(
        album=album,
        submitter=producer,
        status="producer_gate",
        external_composers=["External Gate Author"],
        include_submitter_composer=False,
    )
    t_role_sub.title = "Submitter Role Approval"

    # 5. Revision step with assignee_role="peer_reviewer" -> attributed to peer_rev_user
    t_role_peer = factory.track(
        album=album,
        submitter=composer,
        status="producer_revision",
        peer_reviewer=peer_rev_user,
    )
    t_role_peer.title = "Peer Reviewer Revision"

    # 6. source_followup_pending -> blames producer AND mastering_engineer with clean stage_label
    t_followup = factory.track(
        album=album,
        submitter=composer,
        status=TrackStatus.SOURCE_FOLLOWUP_PENDING.value,
    )
    t_followup.title = "Followup Track"

    # 7. first_revision_request review step with pending == [] -> blames revision-voting reviewer only
    t_first_rev = factory.track(album=album, submitter=composer, status="peer_review")
    t_first_rev.title = "First Revision Request Track"
    db_session.add_all([
        StageAssignment(
            track_id=t_first_rev.id,
            stage_id="peer_review",
            user_id=reviewer_rev.id,
            status=StageAssignmentStatus.COMPLETED,
            decision="needs_revision",
        ),
        StageAssignment(
            track_id=t_first_rev.id,
            stage_id="peer_review",
            user_id=reviewer_pass.id,
            status=StageAssignmentStatus.COMPLETED,
            decision="pass",
        ),
    ])
    db_session.commit()

    res = client.get(f"/api/albums/blockers?album_id={album.id}", headers=auth_headers(producer))
    assert res.status_code == 200
    groups_by_key = {g["person_key"]: g for g in res.json()}

    assert "unassigned" not in groups_by_key

    # 1. External composer blocker (NOT producer)
    assert "external:guest composer" in groups_by_key
    ext_group = groups_by_key["external:guest composer"]
    assert ext_group["is_external"] is True
    assert ext_group["user_id"] is None
    assert ext_group["display_name"] == "Guest Composer"
    assert [it["track_id"] for it in ext_group["items"]] == [t_ext.id]

    # 2. Custom assignee_user_id blocker
    assert f"user:{custom_approver.id}" in groups_by_key
    app_group = groups_by_key[f"user:{custom_approver.id}"]
    assert app_group["display_name"] == "Custom Approver"
    assert [it["track_id"] for it in app_group["items"]] == [t_custom_app.id]

    # 3. Custom member:<id> delivery blocker
    assert f"user:{custom_deliverer.id}" in groups_by_key
    del_group = groups_by_key[f"user:{custom_deliverer.id}"]
    assert del_group["display_name"] == "Custom Deliverer"
    assert [it["track_id"] for it in del_group["items"]] == [t_custom_del.id]
    assert del_group["items"][0]["reason_key"] == "mastering"

    # 4. assignee_role="submitter" on approval step -> external composer
    assert "external:external gate author" in groups_by_key
    assert [it["track_id"] for it in groups_by_key["external:external gate author"]["items"]] == [t_role_sub.id]

    # 5. assignee_role="peer_reviewer" on revision step -> peer_rev_user
    assert f"user:{peer_rev_user.id}" in groups_by_key
    assert [it["track_id"] for it in groups_by_key[f"user:{peer_rev_user.id}"]["items"]] == [t_role_peer.id]

    # 6. source_followup_pending -> producer AND mastering_engineer with clean stage_label
    prod_items = {it["track_id"]: it for it in groups_by_key[f"user:{producer.id}"]["items"]}
    me_items = {it["track_id"]: it for it in groups_by_key[f"user:{me.id}"]["items"]}
    assert set(prod_items.keys()) == {t_followup.id}
    assert set(me_items.keys()) == {t_followup.id}
    assert prod_items[t_followup.id]["stage_label"] != TrackStatus.SOURCE_FOLLOWUP_PENDING.value
    assert prod_items[t_followup.id]["stage_label"] == "Source Follow-up Pending"

    # 7. first_revision_request -> blames reviewer_rev only, NOT reviewer_pass or producer
    assert f"user:{reviewer_rev.id}" in groups_by_key
    assert [it["track_id"] for it in groups_by_key[f"user:{reviewer_rev.id}"]["items"]] == [t_first_rev.id]
    assert f"user:{reviewer_pass.id}" not in groups_by_key
    assert t_first_rev.id not in prod_items
