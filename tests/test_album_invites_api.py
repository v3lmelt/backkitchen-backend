import copy
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.models.album import Album, AlbumInviteCode
from app.models.album_member import AlbumMember
from app.models.circle import Circle, CircleInviteCode, CircleMember
from app.models.invitation import Invitation, InvitationStatus
from app.routers import albums as albums_router
from app.schemas.schemas import JoinAlbumRequest
from app.workflow_defaults import DEFAULT_WORKFLOW_CONFIG


def _create_circle(db_session, owner, name: str = "Test Circle") -> Circle:
    circle = Circle(name=name, description="circle desc", created_by=owner.id)
    db_session.add(circle)
    db_session.flush()
    db_session.add(CircleMember(circle_id=circle.id, user_id=owner.id, role="owner"))
    db_session.commit()
    db_session.refresh(circle)
    return circle


def _create_album(
    db_session,
    *,
    producer,
    mastering_engineer=None,
    circle: Circle | None = None,
    title: str = "Invite Test Album",
    members: list | None = None,
) -> Album:
    album = Album(
        title=title,
        description="album desc",
        cover_color="#123456",
        producer_id=producer.id,
        mastering_engineer_id=mastering_engineer.id if mastering_engineer else None,
        circle_id=circle.id if circle else None,
        circle_name=circle.name if circle else None,
    )
    db_session.add(album)
    db_session.flush()
    member_ids = {producer.id}
    db_session.add(AlbumMember(album_id=album.id, user_id=producer.id))
    for user in members or []:
        if user.id not in member_ids:
            member_ids.add(user.id)
            db_session.add(AlbumMember(album_id=album.id, user_id=user.id))
    db_session.commit()
    db_session.refresh(album)
    return album


def test_create_list_and_revoke_album_invite_codes(client, db_session, factory, auth_headers):
    producer = factory.user(role="producer", username="prod_inv")
    member = factory.user(role="member", username="mem_inv")
    other_album = _create_album(db_session, producer=producer, title="Other Album")
    album = _create_album(db_session, producer=producer, members=[member], title="Main Album")

    # Regular album member cannot create, list, or revoke invite codes
    assert client.post(
        f"/api/albums/{album.id}/invite-codes",
        json={},
        headers=auth_headers(member),
    ).status_code == 403
    assert client.get(
        f"/api/albums/{album.id}/invite-codes",
        headers=auth_headers(member),
    ).status_code == 403

    # Validation checks
    assert client.post(
        f"/api/albums/{album.id}/invite-codes",
        json={"role": "owner"},
        headers=auth_headers(producer),
    ).status_code == 422
    assert client.post(
        f"/api/albums/{album.id}/invite-codes",
        json={"expires_in_days": 91},
        headers=auth_headers(producer),
    ).status_code == 422
    assert client.post(
        f"/api/albums/{album.id}/invite-codes",
        json={"expires_in_days": 0},
        headers=auth_headers(producer),
    ).status_code == 422

    # Producer creates two codes
    r1 = client.post(
        f"/api/albums/{album.id}/invite-codes",
        json={},
        headers=auth_headers(producer),
    )
    assert r1.status_code == 201
    code1 = r1.json()
    assert code1["album_id"] == album.id
    assert code1["role"] == "member"
    assert code1["join_circle"] is False
    assert code1["is_active"] is True
    assert code1["created_by_user"]["id"] == producer.id
    assert len(code1["code"]) >= 8

    r2 = client.post(
        f"/api/albums/{album.id}/invite-codes",
        json={"role": "mastering_engineer", "expires_in_days": 30},
        headers=auth_headers(producer),
    )
    assert r2.status_code == 201
    code2 = r2.json()
    assert code2["role"] == "mastering_engineer"
    assert code2["code"] != code1["code"]

    # Make created_at distinct to verify descending order
    row1 = db_session.get(AlbumInviteCode, code1["id"])
    row2 = db_session.get(AlbumInviteCode, code2["id"])
    row1.created_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    row2.created_at = datetime.now(timezone.utc)
    db_session.commit()

    listed = client.get(
        f"/api/albums/{album.id}/invite-codes",
        headers=auth_headers(producer),
    )
    assert listed.status_code == 200
    items = listed.json()
    assert [item["id"] for item in items] == [code2["id"], code1["id"]]

    # Revoking code via wrong album returns 404
    assert client.delete(
        f"/api/albums/{other_album.id}/invite-codes/{code1['id']}",
        headers=auth_headers(producer),
    ).status_code == 404

    # Regular member cannot revoke
    assert client.delete(
        f"/api/albums/{album.id}/invite-codes/{code1['id']}",
        headers=auth_headers(member),
    ).status_code == 403

    # Producer revokes code1
    rev = client.delete(
        f"/api/albums/{album.id}/invite-codes/{code1['id']}",
        headers=auth_headers(producer),
    )
    assert rev.status_code == 204
    db_session.expire_all()
    assert db_session.get(AlbumInviteCode, code1["id"]).is_active is False

    # Cannot create invite code for archived album
    album.archived_at = datetime.now(timezone.utc)
    db_session.commit()
    archived_resp = client.post(
        f"/api/albums/{album.id}/invite-codes",
        json={},
        headers=auth_headers(producer),
    )
    assert archived_resp.status_code == 400


def test_join_circle_permission_guard(client, db_session, factory, auth_headers):
    owner = factory.user(role="producer", username="c_owner")
    co_prod = factory.user(role="member", username="c_coprod")
    regular_prod = factory.user(role="producer", username="c_reg_prod")
    operator = factory.user(role="member", username="c_op", admin_role="operator")

    # 1. Standalone album (no circle_id): join_circle=True -> 403
    standalone = _create_album(db_session, producer=owner, title="Standalone Album")
    assert client.post(
        f"/api/albums/{standalone.id}/invite-codes",
        json={"join_circle": True},
        headers=auth_headers(owner),
    ).status_code == 403
    assert client.post(
        f"/api/albums/{standalone.id}/invite-codes",
        json={"join_circle": False},
        headers=auth_headers(owner),
    ).status_code == 201

    # 2. Circle-linked album where album producer is only a regular circle member
    circle = _create_circle(db_session, owner, name="Sound Circle")
    db_session.add(CircleMember(circle_id=circle.id, user_id=co_prod.id, role="co_producer"))
    db_session.add(CircleMember(circle_id=circle.id, user_id=regular_prod.id, role="member"))
    db_session.commit()

    album = _create_album(db_session, producer=regular_prod, circle=circle, title="Circle Album")

    # Album producer who is NOT circle manager: join_circle=True -> 403, join_circle=False -> 201
    assert client.post(
        f"/api/albums/{album.id}/invite-codes",
        json={"join_circle": True},
        headers=auth_headers(regular_prod),
    ).status_code == 403
    assert client.post(
        f"/api/albums/{album.id}/invite-codes",
        json={"join_circle": False},
        headers=auth_headers(regular_prod),
    ).status_code == 201

    # Circle owner, co_producer, and operator admin CAN create with join_circle=True
    for manager in (owner, co_prod, operator):
        resp = client.post(
            f"/api/albums/{album.id}/invite-codes",
            json={"join_circle": True},
            headers=auth_headers(manager),
        )
        assert resp.status_code == 201
        assert resp.json()["join_circle"] is True


def test_public_preview_album_invite_code(client, db_session, factory, auth_headers):
    owner = factory.user(role="producer", username="prev_owner")
    member = factory.user(role="member", username="prev_member")
    me = factory.user(role="member", username="prev_me")
    circle = _create_circle(db_session, owner, name="Preview Circle")
    album = _create_album(
        db_session,
        producer=owner,
        mastering_engineer=me,
        circle=circle,
        members=[member],
        title="Preview Album",
    )

    created = client.post(
        f"/api/albums/{album.id}/invite-codes",
        json={"role": "mastering_engineer", "join_circle": True, "expires_in_days": 14},
        headers=auth_headers(owner),
    ).json()
    code = created["code"]

    # Public preview works without Authorization header
    preview = client.get(f"/api/albums/invite-preview/{code}")
    assert preview.status_code == 200
    body = preview.json()
    assert body["code"] == code
    assert body["album_id"] == album.id
    assert body["album_title"] == "Preview Album"
    assert body["album_cover_color"] == "#123456"
    assert body["album_cover_image"] is None
    assert body["album_description"] == "album desc"
    assert body["circle_id"] == circle.id
    assert body["circle_name"] == "Preview Circle"
    assert body["role"] == "mastering_engineer"
    assert body["join_circle"] is True
    assert body["has_mastering_engineer"] is True
    assert body["member_count"] == 2

    # Unknown code -> 404
    assert client.get("/api/albums/invite-preview/doesnotexist").status_code == 404

    # Archived album -> 410
    album.archived_at = datetime.now(timezone.utc)
    db_session.commit()
    assert client.get(f"/api/albums/invite-preview/{code}").status_code == 410
    album.archived_at = None
    db_session.commit()

    # Expired code -> 410
    row = db_session.get(AlbumInviteCode, created["id"])
    row.expires_at = datetime.now(timezone.utc) - timedelta(hours=1)
    db_session.commit()
    assert client.get(f"/api/albums/invite-preview/{code}").status_code == 410

    # Revoked code -> 410
    row.expires_at = datetime.now(timezone.utc) + timedelta(days=7)
    row.is_active = False
    db_session.commit()
    assert client.get(f"/api/albums/invite-preview/{code}").status_code == 410


def test_join_album_idempotency_and_pending_invitation_acceptance(
    client, db_session, factory, auth_headers
):
    producer = factory.user(role="producer", username="join_prod")
    invitee = factory.user(role="member", username="join_user")
    album = _create_album(db_session, producer=producer, title="Join Album")

    # Seed a pending direct Invitation for (album, invitee)
    pending_inv = factory.invitation(
        album=album,
        user=invitee,
        invited_by=producer,
        invitation_status=InvitationStatus.PENDING.value,
    )

    code_data = client.post(
        f"/api/albums/{album.id}/invite-codes",
        json={"role": "member"},
        headers=auth_headers(producer),
    ).json()
    code = code_data["code"]

    # Unauthenticated -> 401
    assert client.post("/api/albums/join", json={"code": code}).status_code == 401

    # Invalid code -> 400
    assert client.post(
        "/api/albums/join",
        json={"code": "invalidcode"},
        headers=auth_headers(invitee),
    ).status_code == 400

    # First join succeeds and marks pending invitation as accepted
    r_join = client.post(
        "/api/albums/join",
        json={"code": code},
        headers=auth_headers(invitee),
    )
    assert r_join.status_code == 200
    assert r_join.json() == {
        "album_id": album.id,
        "album_title": "Join Album",
        "joined_album": True,
        "already_album_member": False,
        "assigned_mastering_engineer": False,
        "mastering_slot_occupied": False,
        "joined_circle": False,
        "circle_id": None,
    }

    db_session.expire_all()
    memberships = db_session.scalars(
        select(AlbumMember).where(
            AlbumMember.album_id == album.id,
            AlbumMember.user_id == invitee.id,
        )
    ).all()
    assert len(memberships) == 1
    assert db_session.get(Invitation, pending_inv.id).status == InvitationStatus.ACCEPTED.value

    # Re-joining is idempotent and reports already_album_member=True
    r_rejoin = client.post(
        "/api/albums/join",
        json={"code": code},
        headers=auth_headers(invitee),
    )
    assert r_rejoin.status_code == 200
    assert r_rejoin.json()["joined_album"] is True
    assert r_rejoin.json()["already_album_member"] is True

    db_session.expire_all()
    assert len(
        db_session.scalars(
            select(AlbumMember).where(
                AlbumMember.album_id == album.id,
                AlbumMember.user_id == invitee.id,
            )
        ).all()
    ) == 1

    # Archived album -> 410
    album.archived_at = datetime.now(timezone.utc)
    db_session.commit()
    assert client.post(
        "/api/albums/join",
        json={"code": code},
        headers=auth_headers(invitee),
    ).status_code == 410
    album.archived_at = None
    db_session.commit()

    # Expired code -> 410 (and deactivated)
    row = db_session.get(AlbumInviteCode, code_data["id"])
    row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=10)
    db_session.commit()
    assert client.post(
        "/api/albums/join",
        json={"code": code},
        headers=auth_headers(invitee),
    ).status_code == 410
    db_session.expire_all()
    assert db_session.get(AlbumInviteCode, code_data["id"]).is_active is False

    # Revoked code -> 410
    row = db_session.get(AlbumInviteCode, code_data["id"])
    row.expires_at = datetime.now(timezone.utc) + timedelta(days=7)
    row.is_active = False
    db_session.commit()
    assert client.post(
        "/api/albums/join",
        json={"code": code},
        headers=auth_headers(invitee),
    ).status_code == 410


def test_join_album_mastering_auto_assign_without_overwrite(
    client, db_session, factory, auth_headers
):
    producer = factory.user(role="producer", username="me_prod")
    me_first = factory.user(role="member", username="me_first")
    me_second = factory.user(role="member", username="me_second")
    album = _create_album(db_session, producer=producer, mastering_engineer=None, title="Master Album")

    code = client.post(
        f"/api/albums/{album.id}/invite-codes",
        json={"role": "mastering_engineer"},
        headers=auth_headers(producer),
    ).json()["code"]

    # Preview before assignment
    assert client.get(f"/api/albums/invite-preview/{code}").json()["has_mastering_engineer"] is False

    # First engineer joins -> auto-assigned
    r1 = client.post(
        "/api/albums/join",
        json={"code": code},
        headers=auth_headers(me_first),
    )
    assert r1.status_code == 200
    assert r1.json()["assigned_mastering_engineer"] is True
    assert r1.json()["mastering_slot_occupied"] is False
    assert r1.json()["already_album_member"] is False

    db_session.expire_all()
    assert db_session.get(Album, album.id).mastering_engineer_id == me_first.id

    # Preview after assignment
    assert client.get(f"/api/albums/invite-preview/{code}").json()["has_mastering_engineer"] is True

    # Same engineer re-joins -> not marked occupied, not newly assigned
    r1_again = client.post(
        "/api/albums/join",
        json={"code": code},
        headers=auth_headers(me_first),
    )
    assert r1_again.status_code == 200
    assert r1_again.json()["already_album_member"] is True
    assert r1_again.json()["assigned_mastering_engineer"] is False
    assert r1_again.json()["mastering_slot_occupied"] is False

    # Second engineer joins -> added as member, mastering slot NOT overwritten
    r2 = client.post(
        "/api/albums/join",
        json={"code": code},
        headers=auth_headers(me_second),
    )
    assert r2.status_code == 200
    assert r2.json()["joined_album"] is True
    assert r2.json()["already_album_member"] is False
    assert r2.json()["assigned_mastering_engineer"] is False
    assert r2.json()["mastering_slot_occupied"] is True

    db_session.expire_all()
    assert db_session.get(Album, album.id).mastering_engineer_id == me_first.id
    assert db_session.scalar(
        select(AlbumMember).where(
            AlbumMember.album_id == album.id,
            AlbumMember.user_id == me_second.id,
        )
    ) is not None


def test_join_album_optional_circle_membership(client, db_session, factory, auth_headers):
    owner = factory.user(role="producer", username="jc_owner")
    user_no_circle = factory.user(role="member", username="jc_no_circle")
    user_member_circle = factory.user(role="member", username="jc_mem_circle")
    user_me_circle = factory.user(role="member", username="jc_me_circle")
    user_already_in_circle = factory.user(role="member", username="jc_existing_cm")

    circle = _create_circle(db_session, owner, name="Optional Circle")
    db_session.add(CircleMember(circle_id=circle.id, user_id=user_already_in_circle.id, role="co_producer"))
    db_session.commit()

    album = _create_album(
        db_session,
        producer=owner,
        mastering_engineer=None,
        circle=circle,
        title="Circle Optional Album",
    )

    # 1. join_circle=False -> does NOT add CircleMember
    code_album_only = client.post(
        f"/api/albums/{album.id}/invite-codes",
        json={"role": "member", "join_circle": False},
        headers=auth_headers(owner),
    ).json()["code"]
    r_no = client.post(
        "/api/albums/join",
        json={"code": code_album_only},
        headers=auth_headers(user_no_circle),
    )
    assert r_no.status_code == 200
    assert r_no.json()["joined_circle"] is False
    assert r_no.json()["circle_id"] is None
    db_session.expire_all()
    assert db_session.scalar(
        select(CircleMember).where(
            CircleMember.circle_id == circle.id,
            CircleMember.user_id == user_no_circle.id,
        )
    ) is None

    # 2. join_circle=True + role="member" -> adds CircleMember(role="member")
    code_with_circle_member = client.post(
        f"/api/albums/{album.id}/invite-codes",
        json={"role": "member", "join_circle": True},
        headers=auth_headers(owner),
    ).json()["code"]
    r_mem = client.post(
        "/api/albums/join",
        json={"code": code_with_circle_member},
        headers=auth_headers(user_member_circle),
    )
    assert r_mem.status_code == 200
    assert r_mem.json()["joined_circle"] is True
    assert r_mem.json()["circle_id"] == circle.id
    db_session.expire_all()
    cm_mem = db_session.scalar(
        select(CircleMember).where(
            CircleMember.circle_id == circle.id,
            CircleMember.user_id == user_member_circle.id,
        )
    )
    assert cm_mem is not None
    assert cm_mem.role == "member"

    # 3. join_circle=True + role="mastering_engineer" -> adds CircleMember(role="mastering_engineer")
    code_with_circle_me = client.post(
        f"/api/albums/{album.id}/invite-codes",
        json={"role": "mastering_engineer", "join_circle": True},
        headers=auth_headers(owner),
    ).json()["code"]
    r_me = client.post(
        "/api/albums/join",
        json={"code": code_with_circle_me},
        headers=auth_headers(user_me_circle),
    )
    assert r_me.status_code == 200
    assert r_me.json()["joined_circle"] is True
    assert r_me.json()["circle_id"] == circle.id
    assert r_me.json()["assigned_mastering_engineer"] is True
    db_session.expire_all()
    cm_me = db_session.scalar(
        select(CircleMember).where(
            CircleMember.circle_id == circle.id,
            CircleMember.user_id == user_me_circle.id,
        )
    )
    assert cm_me is not None
    assert cm_me.role == "mastering_engineer"

    # 4. Existing circle member joining via join_circle=True -> joined_circle=False, role preserved
    r_existing = client.post(
        "/api/albums/join",
        json={"code": code_with_circle_member},
        headers=auth_headers(user_already_in_circle),
    )
    assert r_existing.status_code == 200
    assert r_existing.json()["joined_album"] is True
    assert r_existing.json()["joined_circle"] is False
    assert r_existing.json()["circle_id"] is None
    db_session.expire_all()
    cm_existing = db_session.scalar(
        select(CircleMember).where(
            CircleMember.circle_id == circle.id,
            CircleMember.user_id == user_already_in_circle.id,
        )
    )
    assert cm_existing is not None
    assert cm_existing.role == "co_producer"


def test_album_only_guest_supported_in_circle_album_team_candidates_and_workflow(
    client, db_session, factory, auth_headers
):
    owner = factory.user(role="producer", username="guest_owner")
    circle_mem = factory.user(role="member", username="guest_cmem")
    guest_member = factory.user(role="member", username="guest_only_mem")
    guest_me = factory.user(role="member", username="guest_only_me")
    stranger = factory.user(role="member", username="guest_stranger")

    circle = _create_circle(db_session, owner, name="Guest Support Circle")
    db_session.add(CircleMember(circle_id=circle.id, user_id=circle_mem.id, role="member"))
    db_session.commit()

    album = _create_album(
        db_session,
        producer=owner,
        mastering_engineer=None,
        circle=circle,
        title="Circle Album With Guests",
    )

    code_mem = client.post(
        f"/api/albums/{album.id}/invite-codes",
        json={"role": "member", "join_circle": False},
        headers=auth_headers(owner),
    ).json()["code"]
    code_me = client.post(
        f"/api/albums/{album.id}/invite-codes",
        json={"role": "mastering_engineer", "join_circle": False},
        headers=auth_headers(owner),
    ).json()["code"]

    r_gm = client.post("/api/albums/join", json={"code": code_mem}, headers=auth_headers(guest_member))
    assert r_gm.status_code == 200
    assert r_gm.json()["joined_circle"] is False

    r_gme = client.post("/api/albums/join", json={"code": code_me}, headers=auth_headers(guest_me))
    assert r_gme.status_code == 200
    assert r_gme.json()["joined_circle"] is False
    assert r_gme.json()["assigned_mastering_engineer"] is True

    # Neither guest is in CircleMember
    db_session.expire_all()
    circle_user_ids = set(
        db_session.scalars(
            select(CircleMember.user_id).where(CircleMember.circle_id == circle.id)
        ).all()
    )
    assert guest_member.id not in circle_user_ids
    assert guest_me.id not in circle_user_ids

    # 1. Both album-only guests appear in composer-candidates; stranger does not
    cand_res = client.get(
        f"/api/albums/{album.id}/composer-candidates",
        headers=auth_headers(owner),
    )
    assert cand_res.status_code == 200
    cand_ids = {row["id"] for row in cand_res.json()}
    assert {owner.id, circle_mem.id, guest_member.id, guest_me.id}.issubset(cand_ids)
    assert stranger.id not in cand_ids

    # 2. PATCH /team can keep both album-only guests (member + mastering_engineer) while adding circle_mem
    team_keep = client.patch(
        f"/api/albums/{album.id}/team",
        headers=auth_headers(owner),
        json={
            "mastering_engineer_id": guest_me.id,
            "member_ids": [owner.id, circle_mem.id, guest_member.id, guest_me.id],
        },
    )
    assert team_keep.status_code == 200
    assert team_keep.json()["mastering_engineer_id"] == guest_me.id
    assert {m["user_id"] for m in team_keep.json()["members"]} == {
        owner.id,
        circle_mem.id,
        guest_member.id,
        guest_me.id,
    }

    # Album-only guest member can also be assigned as mastering_engineer_id
    team_switch_me = client.patch(
        f"/api/albums/{album.id}/team",
        headers=auth_headers(owner),
        json={
            "mastering_engineer_id": guest_member.id,
            "member_ids": [owner.id, circle_mem.id, guest_member.id, guest_me.id],
        },
    )
    assert team_switch_me.status_code == 200
    assert team_switch_me.json()["mastering_engineer_id"] == guest_member.id

    # Arbitrary stranger (neither in circle nor on album) is still rejected
    team_bad_member = client.patch(
        f"/api/albums/{album.id}/team",
        headers=auth_headers(owner),
        json={
            "mastering_engineer_id": guest_me.id,
            "member_ids": [owner.id, stranger.id],
        },
    )
    assert team_bad_member.status_code == 400
    team_bad_me = client.patch(
        f"/api/albums/{album.id}/team",
        headers=auth_headers(owner),
        json={
            "mastering_engineer_id": stranger.id,
            "member_ids": [owner.id, guest_member.id],
        },
    )
    assert team_bad_me.status_code == 400

    # 3. PUT /workflow allows album-only guests in reviewer_pool & assignee_user_id, rejects stranger
    wf_with_guests = copy.deepcopy(DEFAULT_WORKFLOW_CONFIG)
    for step in wf_with_guests["steps"]:
        if step["id"] == "peer_review":
            step["assignment_mode"] = "auto"
            step["reviewer_pool"] = [guest_member.id]
        elif step["id"] == "intake":
            step["assignee_user_id"] = guest_me.id

    wf_ok = client.put(
        f"/api/albums/{album.id}/workflow",
        headers=auth_headers(owner),
        json=wf_with_guests,
    )
    assert wf_ok.status_code == 200

    wf_with_stranger = copy.deepcopy(DEFAULT_WORKFLOW_CONFIG)
    for step in wf_with_stranger["steps"]:
        if step["id"] == "peer_review":
            step["assignment_mode"] = "auto"
            step["reviewer_pool"] = [stranger.id]
    wf_bad = client.put(
        f"/api/albums/{album.id}/workflow",
        headers=auth_headers(owner),
        json=wf_with_stranger,
    )
    assert wf_bad.status_code == 400


def test_atomic_mastering_slot_claim_and_concurrent_membership_inserts(
    client, db_session, session_factory, factory, auth_headers
):
    owner = factory.user(role="producer", username="conc_owner")
    me_first = factory.user(role="member", username="conc_me_1")
    me_second = factory.user(role="member", username="conc_me_2")
    circle_mem = factory.user(role="member", username="conc_cmem")
    joiner = factory.user(role="member", username="conc_joiner")

    circle = _create_circle(db_session, owner, name="Concurrency Circle")
    db_session.add(CircleMember(circle_id=circle.id, user_id=circle_mem.id, role="member"))
    db_session.commit()

    album = _create_album(
        db_session,
        producer=owner,
        mastering_engineer=None,
        circle=circle,
        title="Concurrency Album",
    )
    album.auto_add_circle_members = True
    db_session.commit()

    me_code = client.post(
        f"/api/albums/{album.id}/invite-codes",
        json={"role": "mastering_engineer", "join_circle": False},
        headers=auth_headers(owner),
    ).json()["code"]

    # 1. Simulate TOCTOU race: session_a loads album while mastering_engineer_id is still None,
    #    then me_first commits the claim before session_a executes join_album_by_code for me_second.
    session_a = session_factory()
    try:
        stale_album = session_a.get(Album, album.id)
        assert stale_album is not None
        assert stale_album.mastering_engineer_id is None

        r_first = client.post(
            "/api/albums/join",
            json={"code": me_code},
            headers=auth_headers(me_first),
        )
        assert r_first.status_code == 200
        assert r_first.json()["assigned_mastering_engineer"] is True

        # session_a still holds stale_album.mastering_engineer_id == None in its identity map!
        res_second = albums_router.join_album_by_code(
            JoinAlbumRequest(code=me_code),
            db=session_a,
            current_user=me_second,
        )
        assert res_second.assigned_mastering_engineer is False
        assert res_second.mastering_slot_occupied is True
    finally:
        session_a.close()

    db_session.expire_all()
    assert db_session.get(Album, album.id).mastering_engineer_id == me_first.id

    # 2. Simulate concurrent duplicate insert during sync_circle_members_to_album
    session_b = session_factory()
    try:
        stale_album_b = session_b.get(Album, album.id)
        assert stale_album_b is not None
        # Warm stale album.members before circle_mem is inserted concurrently
        _ = list(stale_album_b.members)

        session_writer = session_factory()
        try:
            session_writer.add(AlbumMember(album_id=album.id, user_id=circle_mem.id))
            session_writer.commit()
        finally:
            session_writer.close()

        sync_res = albums_router.sync_circle_members_to_album(
            album.id,
            db=session_b,
            current_user=owner,
        )
        assert sync_res.added_count == 0
    finally:
        session_b.close()

    # 3. join_circle handles pre-existing auto-add AlbumMember and duplicate join cleanly (no 500)
    db_session.add(AlbumMember(album_id=album.id, user_id=joiner.id))
    circle_invite = CircleInviteCode(
        circle_id=circle.id,
        code="CONCCIRC",
        role="member",
        created_by=owner.id,
        expires_at=datetime.now(timezone.utc) + timedelta(days=7),
        is_active=True,
    )
    db_session.add(circle_invite)
    db_session.commit()

    r_join_ok = client.post(
        "/api/circles/join",
        json={"code": "CONCCIRC"},
        headers=auth_headers(joiner),
    )
    assert r_join_ok.status_code == 200

    r_join_dup = client.post(
        "/api/circles/join",
        json={"code": "CONCCIRC"},
        headers=auth_headers(joiner),
    )
    assert r_join_dup.status_code == 400
    assert r_join_dup.json()["detail"] == "Already a member of this circle"
