import asyncio
import json
import logging
import re
import secrets
import tempfile
import time
import uuid
import zipfile
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from typing import AsyncGenerator
from urllib.parse import quote

logger = logging.getLogger(__name__)

from fastapi import APIRouter, BackgroundTasks, Body, Depends, File, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy import func as sqlfunc, func, or_, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, selectinload

from app.admin_permissions import has_admin_role
from app.circle_permissions import album_viewer_circle_role, is_album_manager, is_circle_bound_album_manager, is_circle_manager, require_album_manager
from app.config import MAX_ALBUM_COVER_UPLOAD_SIZE, settings
from app.database import get_db
from app.models.album import ALBUM_ARCHIVE_RETENTION_DAYS, Album, AlbumInviteCode
from app.models.album_member import AlbumMember
from app.models.circle import Circle, CircleMember
from app.models.invitation import Invitation, InvitationStatus
from app.models.issue import Issue, IssueStatus
from app.models.notification import Notification
from app.models.stage_assignment import StageAssignment, StageAssignmentStatus
from app.models.track import Track, TrackStatus
from app.models.track_composer import TrackComposer
from app.models.user import User
from app.models.workflow_event import WorkflowEvent
from app.models.workflow_template import WorkflowTemplate
from app.notifications import notify
from app.realtime import broadcast_track_updated
from app.schemas.schemas import (
    AlbumCircleSyncResponse,
    AlbumCreate,
    AlbumDeadlineUpdate,
    AlbumInviteCodeCreate,
    AlbumInviteCodePreviewRead,
    AlbumInviteCodeRead,
    AlbumMetadataUpdate,
    AlbumRead,
    AlbumStats,
    AlbumTeamUpdate,
    BlockerPersonGroup,
    BlockerRemindRequest,
    BlockerRemindResponse,
    BlockerTrackItem,
    JoinAlbumRequest,
    JoinAlbumResponse,
    TrackOrderUpdate,
    TrackRead,
    UserRead,
    WebhookConfig,
    WebhookDeliveryRead,
    WorkflowConfigSchema,
    WorkflowEventRead,
)
from app.schemas.user import ComposerAccountRead
from app.security import get_current_user
from app.services.album_scope import AlbumScope, album_scope_condition
from app.services.attachments import ALLOWED_IMAGE_EXTENSIONS, ALLOWED_IMAGE_TYPES
from app.services.upload import stream_upload
from app.services.webhook import build_webhook_payload, post_webhook
from app.services.track_queries import (
    album_tracks_completed,
    latest_current_cycle_master_delivery,
    get_album_member_ids,
    get_all_album_member_ids,
    is_album_completed,
    track_composer_actor_ids_for_notify,
)
from app.services.audio_specs import read_specs
from app.schemas.audio_analysis import AudioSpecs
from app.track_permissions import ensure_album_manager, ensure_album_visibility, is_mastering_participant, issue_visible_to_user, peer_identity_anonymize_user_ids_for_viewer
from app.track_serializers import IssueEventAudience, annotate_workflow_step_metadata, build_event_read, build_track_read, issue_event_visible_to_audience
from app.workflow_engine import (
    REVIEW_FORWARD_DECISIONS,
    get_current_step,
    get_steps,
    migrate_tracks_on_workflow_change,
    parse_workflow_config,
    target_is_mastering_related,
)
from app.workflow_defaults import DEFAULT_WORKFLOW_CONFIG
from app.workflow_user_scope import album_reviewer_scope_user_ids, validate_circle_workflow_user_scope

router = APIRouter(prefix="/api/albums", tags=["albums"])


BLOCKER_REMIND_COOLDOWN_SECONDS = 6 * 3600


def _parse_member_role_user_id(role_spec: str | None) -> int | None:
    if not role_spec or not role_spec.startswith("member:"):
        return None
    try:
        return int(role_spec.split(":", 1)[1])
    except (ValueError, IndexError):
        return None


def _compute_producer_blockers(
    album_id: int | None,
    current_user: User,
    db: Session,
) -> list[BlockerPersonGroup]:
    """Return active tracks grouped by the person currently blocking progress."""
    if album_id is not None:
        album = ensure_album_manager(album_id, current_user, db)
        if album.archived_at is not None:
            return []
        managed_albums = [album]
    else:
        all_albums = list(
            db.scalars(
                select(Album).where(Album.archived_at.is_(None)).order_by(Album.id)
            ).all()
        )
        managed_albums = [a for a in all_albums if is_album_manager(a, current_user, db)]

    if not managed_albums:
        return []

    album_by_id = {a.id: a for a in managed_albums}
    config_by_album = {a.id: parse_workflow_config(a) for a in managed_albums}

    tracks = list(
        db.scalars(
            select(Track)
            .options(
                selectinload(Track.composer_links),
                selectinload(Track.external_composer_links),
                selectinload(Track.stage_assignments),
                selectinload(Track.master_deliveries),
            )
            .where(
                Track.album_id.in_(list(album_by_id.keys())),
                Track.archived_at.is_(None),
                Track.status.notin_([TrackStatus.COMPLETED.value, TrackStatus.REJECTED.value]),
            )
            .order_by(Track.updated_at.asc(), Track.id.asc())
        ).all()
    )

    if not tracks:
        return []

    # Collect referenced user IDs for a single batch query
    needed_user_ids: set[int] = set()
    for a in managed_albums:
        if a.producer_id:
            needed_user_ids.add(a.producer_id)
        if a.mastering_engineer_id:
            needed_user_ids.add(a.mastering_engineer_id)
    for cfg in config_by_album.values():
        for wf_step in get_steps(cfg):
            if wf_step.assignee_user_id is not None:
                needed_user_ids.add(wf_step.assignee_user_id)
            member_uid = _parse_member_role_user_id(wf_step.assignee_role)
            if member_uid is not None:
                needed_user_ids.add(member_uid)
    for t in tracks:
        if t.submitter_id:
            needed_user_ids.add(t.submitter_id)
        if t.proxy_uploader_id:
            needed_user_ids.add(t.proxy_uploader_id)
        if t.peer_reviewer_id:
            needed_user_ids.add(t.peer_reviewer_id)
        for cl in t.composer_links:
            needed_user_ids.add(cl.user_id)
        for sa in t.stage_assignments:
            needed_user_ids.add(sa.user_id)

    users_by_id: dict[int, User] = {}
    if needed_user_ids:
        for u in db.scalars(select(User).where(User.id.in_(needed_user_ids))).all():
            users_by_id[u.id] = u

    groups_map: dict[str, dict] = {}

    def _add_blocker(
        person_key: str,
        *,
        user_id: int | None,
        display_name: str,
        avatar_image: str | None,
        is_external: bool,
        item: BlockerTrackItem,
    ) -> None:
        entry = groups_map.get(person_key)
        if entry is None:
            entry = {
                "person_key": person_key,
                "user_id": user_id,
                "display_name": display_name,
                "avatar_image": avatar_image,
                "is_external": is_external,
                "items": [],
                "seen_tracks": set(),
            }
            groups_map[person_key] = entry
        if item.track_id not in entry["seen_tracks"]:
            entry["seen_tracks"].add(item.track_id)
            entry["items"].append(item)

    def _add_user_blocker(uid: int | None, item: BlockerTrackItem) -> None:
        if uid is not None and uid in users_by_id:
            u = users_by_id[uid]
            _add_blocker(
                f"user:{u.id}",
                user_id=u.id,
                display_name=u.display_name,
                avatar_image=u.avatar_image,
                is_external=False,
                item=item,
            )
        else:
            _add_blocker(
                "unassigned",
                user_id=None,
                display_name="",
                avatar_image=None,
                is_external=False,
                item=item,
            )

    def _add_composer_blockers(track: Track, item: BlockerTrackItem) -> None:
        platform_ids = [cl.user_id for cl in track.composer_links]
        if platform_ids:
            for uid in platform_ids:
                _add_user_blocker(uid, item)
            return
        ext_names = [ec.name.strip() for ec in track.external_composer_links if ec.name and ec.name.strip()]
        if not ext_names and track.external_submitter_name and track.external_submitter_name.strip():
            ext_names = [track.external_submitter_name.strip()]
        if ext_names:
            for name in ext_names:
                _add_blocker(
                    f"external:{name.lower()}",
                    user_id=None,
                    display_name=name,
                    avatar_image=None,
                    is_external=True,
                    item=item,
                )
            return
        _add_user_blocker(track.submitter_id or track.proxy_uploader_id, item)

    for track in tracks:
        album = album_by_id[track.album_id]
        config = config_by_album[track.album_id]
        step = get_current_step(config, track)
        stage_label = step.label if step is not None else track.status

        def _make_item(reason_key: str) -> BlockerTrackItem:
            return BlockerTrackItem(
                track_id=track.id,
                track_title=track.title,
                track_number=track.track_number,
                album_id=album.id,
                album_title=album.title,
                status=track.status,
                stage_label=stage_label,
                reason_key=reason_key,
                updated_at=track.updated_at,
            )

        def _add_step_assignee_blockers(reason_key: str) -> None:
            item = _make_item(reason_key)
            if step.assignee_user_id is not None:
                _add_user_blocker(step.assignee_user_id, item)
                return
            role = step.assignee_role
            if role == "submitter":
                _add_composer_blockers(track, item)
            elif role == "producer":
                _add_user_blocker(album.producer_id, item)
            elif role == "mastering_engineer":
                _add_user_blocker(album.mastering_engineer_id, item)
            elif role == "peer_reviewer":
                _add_user_blocker(track.peer_reviewer_id, item)
            elif role and role.startswith("member:"):
                _add_user_blocker(_parse_member_role_user_id(role), item)
            elif step.type == "revision":
                _add_composer_blockers(track, item)
            elif step.type == "delivery":
                _add_user_blocker(album.mastering_engineer_id, item)
            else:
                _add_user_blocker(album.producer_id, item)

        if step is None:
            if track.status == TrackStatus.SOURCE_FOLLOWUP_PENDING.value:
                stage_label = "Source Follow-up Pending"
                item = _make_item("producer_action")
                _add_user_blocker(album.producer_id, item)
                if album.mastering_engineer_id is not None:
                    _add_user_blocker(album.mastering_engineer_id, item)
                continue
            _add_user_blocker(album.producer_id, _make_item("producer_action"))
            continue

        is_final_review = step.ui_variant == "final_review" or step.id == "final_review"
        if is_final_review:
            delivery = latest_current_cycle_master_delivery(track)
            item = _make_item("final_review")
            if delivery is None or delivery.producer_approved_at is None:
                _add_user_blocker(album.producer_id, item)
            if delivery is None or delivery.submitter_approved_at is None:
                _add_composer_blockers(track, item)
            continue

        if step.type == "review":
            active_assignments = [
                sa
                for sa in track.stage_assignments
                if sa.stage_id == step.id
                and sa.status in {StageAssignmentStatus.PENDING, StageAssignmentStatus.COMPLETED}
            ]
            if not active_assignments:
                _add_user_blocker(album.producer_id, _make_item("assign_reviewer"))
            else:
                pending = [sa for sa in active_assignments if sa.status == StageAssignmentStatus.PENDING]
                if pending:
                    item = _make_item("peer_review")
                    for sa in pending:
                        _add_user_blocker(sa.user_id, item)
                else:
                    revision_voters = (
                        [
                            sa
                            for sa in active_assignments
                            if sa.status == StageAssignmentStatus.COMPLETED
                            and sa.decision is not None
                            and sa.decision not in REVIEW_FORWARD_DECISIONS
                        ]
                        if getattr(step, "revision_decision_policy", None) == "first_revision_request"
                        else []
                    )
                    if revision_voters:
                        item = _make_item("peer_review")
                        for sa in revision_voters:
                            _add_user_blocker(sa.user_id, item)
                    else:
                        _add_user_blocker(album.producer_id, _make_item("producer_action"))
            continue

        if step.type == "revision":
            reason_key = (
                "mastering"
                if step.assignee_user_id is None and step.assignee_role == "mastering_engineer"
                else "revision"
            )
            _add_step_assignee_blockers(reason_key)
            continue

        if step.type == "delivery":
            _add_step_assignee_blockers("mastering")
            continue

        # Default approval step (intake, producer_gate, custom approval)
        _add_step_assignee_blockers("producer_action")

    platform_user_ids = [
        entry["user_id"]
        for entry in groups_map.values()
        if entry["items"] and entry["user_id"] is not None
    ]
    last_reminded_by_user: dict[int, datetime] = {}
    if platform_user_ids:
        rows = db.execute(
            select(Notification.user_id, func.max(Notification.created_at))
            .where(
                Notification.user_id.in_(platform_user_ids),
                Notification.type == "producer_blocker_reminder",
            )
            .group_by(Notification.user_id)
        ).all()
        for uid, ts in rows:
            if ts is not None:
                last_reminded_by_user[uid] = ts

    result = [
        BlockerPersonGroup(
            person_key=entry["person_key"],
            user_id=entry["user_id"],
            display_name=entry["display_name"],
            avatar_image=entry["avatar_image"],
            is_external=entry["is_external"],
            track_count=len(entry["items"]),
            last_reminded_at=last_reminded_by_user.get(entry["user_id"])
            if entry["user_id"] is not None
            else None,
            items=sorted(entry["items"], key=lambda it: (it.updated_at, it.track_id)),
        )
        for entry in groups_map.values()
        if entry["items"]
    ]
    result.sort(key=lambda g: (-g.track_count, g.display_name.lower()))
    return result


@router.get("/blockers", response_model=list[BlockerPersonGroup])
def get_producer_blockers(
    album_id: int | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[BlockerPersonGroup]:
    """Return active tracks grouped by the person currently blocking progress."""
    return _compute_producer_blockers(album_id, current_user, db)


@router.post("/blockers/remind", response_model=BlockerRemindResponse)
def remind_blocker_person(
    payload: BlockerRemindRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> BlockerRemindResponse:
    """Send a rate-limited in-app reminder to a platform member holding up active tracks."""
    if payload.user_id == current_user.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You cannot send a reminder to yourself.",
        )

    groups = _compute_producer_blockers(payload.album_id, current_user, db)
    target_group = next(
        (g for g in groups if not g.is_external and g.user_id == payload.user_id),
        None,
    )
    if target_group is None or not target_group.items:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No active tracks are waiting on this member.",
        )

    now = datetime.now(timezone.utc)
    if target_group.last_reminded_at is not None:
        last_ts = target_group.last_reminded_at
        if last_ts.tzinfo is None:
            last_ts = last_ts.replace(tzinfo=timezone.utc)
        elapsed = (now - last_ts).total_seconds()
        if elapsed < BLOCKER_REMIND_COOLDOWN_SECONDS:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="This member was already reminded recently. Please wait before nudging again.",
            )

    preview_titles = "、".join(item.track_title for item in target_group.items[:3])
    if target_group.track_count > 3:
        preview_titles += f" 等 {target_group.track_count} 首曲目"
    first_item = target_group.items[0]

    notify(
        db,
        [payload.user_id],
        "producer_blocker_reminder",
        "催办提醒",
        f"{current_user.display_name} 提醒你及时处理：{preview_titles}",
        related_track_id=first_item.track_id,
        album_id=first_item.album_id,
        background_tasks=background_tasks,
    )
    db.commit()

    return BlockerRemindResponse(
        reminded=True,
        track_count=target_group.track_count,
        last_reminded_at=now,
    )


def _generate_unique_album_invite_code(db: Session) -> str:
    for _ in range(10):
        candidate = secrets.token_urlsafe(10)[:12]
        exists = db.scalar(
            select(AlbumInviteCode.id).where(AlbumInviteCode.code == candidate)
        )
        if exists is None:
            return candidate
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Failed to generate a unique invite code.",
    )


def _normalize_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


@router.get("/invite-preview/{code}", response_model=AlbumInviteCodePreviewRead)
def preview_album_invite_code(
    code: str,
    db: Session = Depends(get_db),
) -> AlbumInviteCodePreviewRead:
    invite = db.scalar(
        select(AlbumInviteCode).where(AlbumInviteCode.code == code.strip())
    )
    if invite is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Invite link not found.",
        )

    album = db.get(Album, invite.album_id)
    if album is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Album not found.",
        )

    if not invite.is_active:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="This invite link has been revoked.",
        )

    now = datetime.now(timezone.utc)
    if now > _normalize_utc(invite.expires_at):
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="This invite link has expired.",
        )

    if album.archived_at is not None:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="This album has been archived.",
        )

    circle = (
        album.circle or db.get(Circle, album.circle_id)
        if album.circle_id is not None
        else None
    )
    circle_name = circle.name if circle is not None else album.circle_name

    return AlbumInviteCodePreviewRead(
        code=invite.code,
        album_id=album.id,
        album_title=album.title,
        album_cover_color=album.cover_color,
        album_cover_image=album.cover_image,
        album_description=album.description,
        circle_id=album.circle_id,
        circle_name=circle_name,
        role=invite.role,
        join_circle=bool(invite.join_circle and album.circle_id is not None),
        has_mastering_engineer=album.mastering_engineer_id is not None,
        expires_at=invite.expires_at,
        member_count=len(album.members),
    )


@router.post("/join", response_model=JoinAlbumResponse, status_code=status.HTTP_200_OK)
def join_album_by_code(
    data: JoinAlbumRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> JoinAlbumResponse:
    invite = db.scalar(
        select(AlbumInviteCode).where(AlbumInviteCode.code == data.code.strip())
    )
    if invite is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid invite code.",
        )

    if not invite.is_active:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="This invite link has been revoked.",
        )

    now = datetime.now(timezone.utc)
    if now > _normalize_utc(invite.expires_at):
        invite.is_active = False
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="This invite link has expired.",
        )

    album = db.get(Album, invite.album_id)
    if album is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Album not found.",
        )

    if album.archived_at is not None:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="This album has been archived.",
        )

    album_member_res = db.execute(
        sqlite_insert(AlbumMember)
        .values(album_id=album.id, user_id=current_user.id)
        .on_conflict_do_nothing(index_elements=["album_id", "user_id"])
    )
    already_album_member = album_member_res.rowcount == 0

    pending_invitations = db.scalars(
        select(Invitation).where(
            Invitation.album_id == album.id,
            Invitation.user_id == current_user.id,
            Invitation.status == InvitationStatus.PENDING.value,
        )
    ).all()
    for pending_inv in pending_invitations:
        pending_inv.status = InvitationStatus.ACCEPTED.value

    assigned_mastering_engineer = False
    mastering_slot_occupied = False
    if invite.role == "mastering_engineer":
        res = db.execute(
            update(Album)
            .where(Album.id == album.id, Album.mastering_engineer_id.is_(None))
            .values(mastering_engineer_id=current_user.id),
            execution_options={"synchronize_session": False},
        )
        if res.rowcount == 1:
            assigned_mastering_engineer = True
            db.expire(album, ["mastering_engineer_id"])
        else:
            current_me_id = db.scalar(
                select(Album.mastering_engineer_id).where(Album.id == album.id)
            )
            if current_me_id is not None and current_me_id != current_user.id:
                mastering_slot_occupied = True

    joined_circle = False
    if invite.join_circle and album.circle_id is not None:
        circle = db.get(Circle, album.circle_id)
        if circle is not None and circle.created_by != current_user.id:
            circle_role = (
                "mastering_engineer"
                if invite.role == "mastering_engineer"
                else "member"
            )
            circle_member_res = db.execute(
                sqlite_insert(CircleMember)
                .values(
                    circle_id=album.circle_id,
                    user_id=current_user.id,
                    role=circle_role,
                )
                .on_conflict_do_nothing(index_elements=["circle_id", "user_id"])
            )
            joined_circle = circle_member_res.rowcount == 1

    db.commit()

    return JoinAlbumResponse(
        album_id=album.id,
        album_title=album.title,
        joined_album=True,
        already_album_member=already_album_member,
        assigned_mastering_engineer=assigned_mastering_engineer,
        mastering_slot_occupied=mastering_slot_occupied,
        joined_circle=joined_circle,
        circle_id=album.circle_id if joined_circle else None,
    )


@router.post(
    "/{album_id}/invite-codes",
    response_model=AlbumInviteCodeRead,
    status_code=status.HTTP_201_CREATED,
)
def create_album_invite_code(
    album_id: int,
    data: AlbumInviteCodeCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> AlbumInviteCode:
    album = ensure_album_manager(album_id, current_user, db)
    if album.archived_at is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot create invite codes for an archived album.",
        )

    if data.join_circle:
        if album.circle_id is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This album is not linked to a circle.",
            )
        circle = album.circle or db.get(Circle, album.circle_id)
        if circle is None or not is_circle_manager(circle, current_user, db):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only a circle manager can create invite codes that also grant circle membership.",
            )

    code = _generate_unique_album_invite_code(db)
    expires_at = datetime.now(timezone.utc) + timedelta(days=data.expires_in_days)
    invite = AlbumInviteCode(
        album_id=album.id,
        code=code,
        role=data.role,
        join_circle=data.join_circle,
        created_by=current_user.id,
        expires_at=expires_at,
        is_active=True,
    )
    db.add(invite)
    db.commit()
    db.refresh(invite)
    return invite


@router.get("/{album_id}/invite-codes", response_model=list[AlbumInviteCodeRead])
def list_album_invite_codes(
    album_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[AlbumInviteCode]:
    ensure_album_manager(album_id, current_user, db)
    codes = db.scalars(
        select(AlbumInviteCode)
        .where(AlbumInviteCode.album_id == album_id)
        .order_by(AlbumInviteCode.created_at.desc(), AlbumInviteCode.id.desc())
    ).all()
    return list(codes)


@router.delete(
    "/{album_id}/invite-codes/{code_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def revoke_album_invite_code(
    album_id: int,
    code_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> None:
    ensure_album_manager(album_id, current_user, db)
    invite = db.get(AlbumInviteCode, code_id)
    if invite is None or invite.album_id != album_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Invite code not found.",
        )
    invite.is_active = False
    db.commit()


@router.get("/{album_id}/composer-candidates", response_model=list[ComposerAccountRead])
def list_composer_candidates(
    album_id: int,
    q: str = Query(default="", max_length=100),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[ComposerAccountRead]:
    album = db.get(Album, album_id)
    if album is None:
        raise HTTPException(status_code=404, detail="Album not found.")
    require_album_manager(album, current_user, db)

    query = q.strip()
    statement = select(User).where(User.deleted_at.is_(None), User.suspended_at.is_(None))
    if album.circle_id is not None:
        user_ids = album_reviewer_scope_user_ids(db, album)
        if not user_ids:
            return []
        statement = statement.where(User.id.in_(user_ids))
    elif not query:
        return []

    if query:
        matches = [
            User.username.icontains(query, autoescape=True),
            User.display_name.icontains(query, autoescape=True),
        ]
        if query.isascii() and query.isdecimal() and 1 <= int(query) <= 9007199254740991:
            matches.append(User.id == int(query))
        statement = statement.where(or_(*matches))

    return [
        ComposerAccountRead.model_validate(user)
        for user in db.scalars(statement.order_by(User.id).limit(50)).all()
    ]


def _parse_album_json(value: str | None, *, fallback: str) -> list[str] | dict[str, str] | None:
    if not value:
        return None
    try:
        return json.loads(value)
    except Exception:
        logger.warning("Album JSON field %s could not be parsed.", fallback)
        return None


def _workflow_config_to_schema(album: Album) -> WorkflowConfigSchema | None:
    if not album.workflow_config:
        return None
    try:
        return annotate_workflow_step_metadata(
            WorkflowConfigSchema(**json.loads(album.workflow_config))
        )
    except Exception:
        logger.warning(
            "Album %d has an invalid workflow_config and will be read without it.",
            album.id,
        )
        return None


def _ensure_circle_access(circle_id: int | None, current_user: User, db: Session) -> Circle | None:
    if circle_id is None:
        return None
    circle = db.get(Circle, circle_id)
    if circle is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Circle not found.")
    membership = db.execute(
        select(CircleMember.id).where(
            CircleMember.circle_id == circle_id,
            CircleMember.user_id == current_user.id,
        )
    ).scalar_one_or_none()
    if membership is None and circle.created_by != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not a member of this circle.")
    return circle


def _resolve_album_workflow(
    payload: AlbumCreate,
    current_user: User,
    db: Session,
) -> tuple[Circle | None, WorkflowTemplate | None, dict]:
    circle = _ensure_circle_access(payload.circle_id, current_user, db)

    template: WorkflowTemplate | None = None
    if payload.workflow_template_id is not None:
        template = db.get(WorkflowTemplate, payload.workflow_template_id)
        if template is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Workflow template not found.",
            )
        if payload.circle_id is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Workflow template requires a circle.",
            )
        if template.circle_id != payload.circle_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Workflow template does not belong to this circle.",
            )

    if payload.workflow_config is not None:
        workflow_config = payload.workflow_config.model_dump(mode="json")
    elif template is not None:
        workflow_config = WorkflowConfigSchema(
            **json.loads(template.workflow_config)
        ).model_dump(mode="json")
    else:
        workflow_config = DEFAULT_WORKFLOW_CONFIG

    validate_circle_workflow_user_scope(workflow_config, db, payload.circle_id)
    return circle, template, workflow_config


def _ensure_album_create_allowed(circle: Circle | None, current_user: User, db: Session) -> None:
    if has_admin_role(current_user, "operator") or current_user.role == "producer":
        return
    if circle is not None and is_circle_manager(circle, current_user, db):
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Only producers or circle managers can create albums.",
    )


def _validate_album_team_payload(
    album: Album,
    payload: AlbumTeamUpdate,
    current_user: User,
    db: Session,
) -> tuple[int | None, set[int]]:
    if payload.mastering_engineer_id is not None:
        mastering_engineer = db.get(User, payload.mastering_engineer_id)
        if mastering_engineer is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Mastering engineer not found.",
            )

    desired_member_ids = set(payload.member_ids)
    desired_member_ids.add(current_user.id)

    if album.circle_id is not None:
        allowed_member_ids = album_reviewer_scope_user_ids(db, album)
        invalid_ids = desired_member_ids - allowed_member_ids
        if invalid_ids:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Users {sorted(invalid_ids)} are not members of this album's circle.",
            )
        if (
            payload.mastering_engineer_id is not None
            and payload.mastering_engineer_id not in allowed_member_ids
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Mastering engineer is not a member of this album's circle.",
            )
    else:
        for user_id in desired_member_ids:
            if db.get(User, user_id) is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"User {user_id} not found.",
                )

    return payload.mastering_engineer_id, desired_member_ids


def _apply_album_team_changes(
    album: Album,
    mastering_engineer_id: int | None,
    desired_member_ids: set[int],
    db: Session,
) -> None:
    album.mastering_engineer_id = mastering_engineer_id

    existing_members = {member.user_id: member for member in album.members}
    for user_id, member in list(existing_members.items()):
        if user_id not in desired_member_ids:
            db.delete(member)
    for user_id in desired_member_ids:
        if user_id not in existing_members:
            db.add(AlbumMember(album_id=album.id, user_id=user_id))


def _iter_visible_album_events(
    albums: list[Album],
    active_album_ids: set[int],
    db: Session,
    current_user: User,
    *,
    event_type: str | None = None,
) -> Iterator[tuple[int, WorkflowEventRead]]:
    """Read bounded event pages; callers remove albums after their visible cap."""
    if not active_album_ids:
        return
    album_by_id = {album.id: album for album in albums}
    album_managers = {
        album.id: is_album_manager(album, current_user, db)
        for album in albums
    }
    fallback_audiences = {
        album.id: IssueEventAudience(
            album=album,
            known_issue_ids=frozenset(),
            visible_issue_ids=frozenset(),
            can_see_mastering=album_managers[album.id] or current_user.id == album.mastering_engineer_id,
        )
        for album in albums
    }
    audiences_by_track: dict[int, IssueEventAudience] = {}
    anonymize_by_album: dict[int, set[int]] = defaultdict(set)
    tracks = db.scalars(
        select(Track)
        .where(Track.album_id.in_(active_album_ids))
        .options(
            selectinload(Track.composer_links),
            selectinload(Track.issues).load_only(
                Issue.id, Issue.track_id, Issue.phase, Issue.status, Issue.master_delivery_id,
            ),
        )
    ).all()
    for track in tracks:
        album = album_by_id[track.album_id]
        participant = is_mastering_participant(
            current_user, track, album, viewer_is_album_manager=album_managers[album.id],
        )
        audiences_by_track[track.id] = IssueEventAudience(
            album=album,
            known_issue_ids=frozenset(issue.id for issue in track.issues),
            visible_issue_ids=frozenset(
                issue.id for issue in track.issues
                if issue_visible_to_user(
                    issue, track, current_user,
                    viewer_is_album_manager=album_managers[album.id],
                    viewer_is_mastering_participant=participant,
                )
            ),
            can_see_mastering=participant,
        )
        anonymize_by_album[album.id].update(
            peer_identity_anonymize_user_ids_for_viewer(db, track, album, current_user)
        )

    actors_by_id: dict[int, User] = {}
    fetched_actor_ids: set[int] = set()
    cursor: tuple[datetime, int] | None = None
    page_size = 100
    while active_album_ids:
        statement = select(WorkflowEvent).where(WorkflowEvent.album_id.in_(active_album_ids))
        if event_type:
            statement = statement.where(WorkflowEvent.event_type == event_type)
        if cursor is not None:
            created_at, event_id = cursor
            statement = statement.where(or_(
                WorkflowEvent.created_at < created_at,
                (WorkflowEvent.created_at == created_at) & (WorkflowEvent.id < event_id),
            ))
        page = list(db.scalars(
            statement.order_by(WorkflowEvent.created_at.desc(), WorkflowEvent.id.desc()).limit(page_size)
        ).all())
        if not page:
            return
        actor_ids = {
            event.actor_user_id for event in page
            if event.actor_user_id is not None and event.actor_user_id not in fetched_actor_ids
        }
        if actor_ids:
            actors_by_id.update({
                actor.id: actor
                for actor in db.scalars(select(User).where(User.id.in_(actor_ids))).all()
            })
            fetched_actor_ids.update(actor_ids)
        for event in page:
            if event.album_id not in active_album_ids:
                continue
            audience = audiences_by_track.get(event.track_id)
            if audience is None or audience.album.id != event.album_id:
                audience = fallback_audiences[event.album_id]
            event_read = build_event_read(
                event, db, users_cache=actors_by_id,
                anonymize_user_ids=anonymize_by_album.get(event.album_id),
            )
            if issue_event_visible_to_audience(event.event_type, event_read.payload, audience):
                yield event.album_id, event_read
        if len(page) < page_size:
            return
        cursor = page[-1].created_at, page[-1].id


def _build_album_stats_summary_map(
    albums: list[Album],
    db: Session,
    current_user: User,
    *,
    recent_event_limit: int = 10,
) -> dict[int, AlbumStats]:
    if not albums:
        return {}

    album_by_id = {album.id: album for album in albums}
    album_ids = list(album_by_id)
    stats_by_id = {
        album.id: AlbumStats(
            total_tracks=0,
            by_status={},
            open_issues=0,
            recent_events=[],
            deadline=album.deadline,
            overdue_track_count=0,
        )
        for album in albums
    }

    status_rows = db.execute(
        select(Track.album_id, Track.status, sqlfunc.count(Track.id))
        .where(
            Track.album_id.in_(album_ids),
            Track.archived_at.is_(None),
            Track.status != TrackStatus.REJECTED,
        )
        .group_by(Track.album_id, Track.status)
    ).all()
    for album_id, track_status, count in status_rows:
        stats = stats_by_id[album_id]
        stats.by_status[track_status] = count
        stats.total_tracks += count

    for stats in stats_by_id.values():
        stats.is_completed = album_tracks_completed(
            stats.total_tracks, stats.by_status.get(TrackStatus.COMPLETED, 0)
        )

    open_issue_rows = db.execute(
        select(Track.album_id, sqlfunc.count(Issue.id))
        .join(Issue, Issue.track_id == Track.id)
        .where(
            Track.album_id.in_(album_ids),
            Issue.status == IssueStatus.OPEN,
        )
        .group_by(Track.album_id)
    ).all()
    for album_id, count in open_issue_rows:
        stats_by_id[album_id].open_issues = count

    phase_deadline_album_ids = [album.id for album in albums if album.phase_deadlines]
    if phase_deadline_album_ids:
        phase_deadlines_by_album = {
            album.id: _parse_album_json(album.phase_deadlines, fallback="phase_deadlines") or {}
            for album in albums
            if album.phase_deadlines
        }
        phase_track_rows = db.execute(
            select(Track.album_id, Track.status)
            .where(
                Track.album_id.in_(phase_deadline_album_ids),
                Track.archived_at.is_(None),
                Track.status != TrackStatus.REJECTED,
            )
        ).all()
        phase_status_map = {
            "peer_review": {"peer_review", "peer_revision"},
            "mastering": {"mastering", "mastering_revision"},
            "final_review": {"final_review"},
        }
        now = datetime.now(timezone.utc)
        for album_id, track_status in phase_track_rows:
            deadlines = phase_deadlines_by_album.get(album_id, {})
            for phase_key, statuses in phase_status_map.items():
                if track_status not in statuses:
                    continue
                raw_deadline = deadlines.get(phase_key)
                if raw_deadline is None:
                    break
                try:
                    deadline = datetime.fromisoformat(raw_deadline)
                    if deadline.tzinfo is None:
                        deadline = deadline.replace(tzinfo=timezone.utc)
                    if now > deadline:
                        stats_by_id[album_id].overdue_track_count += 1
                except (TypeError, ValueError):
                    pass
                break

    if recent_event_limit > 0:
        active_album_ids = set(album_ids)
        for album_id, event_read in _iter_visible_album_events(albums, active_album_ids, db, current_user):
            recent = stats_by_id[album_id].recent_events
            recent.append(event_read)
            if len(recent) >= recent_event_limit:
                active_album_ids.remove(album_id)
            if not active_album_ids:
                break

    return stats_by_id


def _read_album_with_summary(album: Album, db: Session, current_user: User) -> AlbumRead:
    summary = _build_album_stats_summary_map([album], db, current_user).get(album.id)
    return _album_to_read(album, db, current_user=current_user, summary=summary)


def _album_to_read(
    album: Album,
    db: Session,
    *,
    current_user: User | None = None,
    summary: AlbumStats | None = None,
    viewer_is_album_manager: bool | None = None,
) -> AlbumRead:
    members = [
        {
            "id": member.id,
            "user_id": member.user_id,
            "created_at": member.created_at,
            "user": UserRead.model_validate(member.user),
        }
        for member in album.members
    ]
    phase_deadlines = _parse_album_json(album.phase_deadlines, fallback="phase_deadlines")
    genres = _parse_album_json(album.genres, fallback="genres")
    workflow_config = _workflow_config_to_schema(album)
    track_count = summary.total_tracks if summary is not None else (
        db.scalar(
            select(func.count()).select_from(Track).where(
                Track.album_id == album.id,
                Track.archived_at.is_(None),
                Track.status != TrackStatus.REJECTED,
            )
        ) or 0
    )
    template_name = None
    if album.workflow_template_id and album.workflow_template:
        template_name = album.workflow_template.name

    resolved_viewer_is_album_manager = (
        viewer_is_album_manager
        if viewer_is_album_manager is not None
        else is_album_manager(album, current_user, db) if current_user is not None else False
    )
    resolved_viewer_can_force_track_status = (
        is_circle_bound_album_manager(album, current_user, db)
        if current_user is not None
        else False
    )
    resolved_viewer_circle_role = (
        album_viewer_circle_role(album, current_user, db)
        if current_user is not None
        else None
    )

    return AlbumRead(
        id=album.id,
        title=album.title,
        description=album.description,
        cover_color=album.cover_color,
        release_date=album.release_date,
        catalog_number=album.catalog_number,
        circle_id=album.circle_id,
        circle_name=album.circle_name,
        quick_followup_enabled=album.quick_followup_enabled,
        auto_add_circle_members=album.auto_add_circle_members,
        genres=genres,
        cover_image=album.cover_image,
        producer_id=album.producer_id,
        mastering_engineer_id=album.mastering_engineer_id,
        viewer_is_album_manager=resolved_viewer_is_album_manager,
        viewer_can_force_track_status=resolved_viewer_can_force_track_status,
        viewer_circle_role=resolved_viewer_circle_role,
        deadline=album.deadline,
        phase_deadlines=phase_deadlines,
        workflow_config=workflow_config,
        audio_specs=read_specs(album.audio_specs),
        workflow_template_id=album.workflow_template_id,
        workflow_template_name=template_name,
        created_at=album.created_at,
        updated_at=album.updated_at,
        archived_at=album.archived_at,
        is_completed=summary.is_completed if summary is not None else is_album_completed(db, album.id),
        track_count=track_count,
        total_tracks=summary.total_tracks if summary is not None else track_count,
        by_status=summary.by_status if summary is not None else {},
        open_issues=summary.open_issues if summary is not None else 0,
        recent_events=summary.recent_events if summary is not None else [],
        overdue_track_count=summary.overdue_track_count if summary is not None else 0,
        producer=UserRead.model_validate(album.producer) if album.producer else None,
        mastering_engineer=(
            UserRead.model_validate(album.mastering_engineer)
            if album.mastering_engineer
            else None
        ),
        members=members,
    )


@router.post("", response_model=AlbumRead, status_code=status.HTTP_201_CREATED)
def create_album(
    payload: AlbumCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> AlbumRead:
    if payload.circle_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Circle is required when creating an album.",
        )
    circle, workflow_template, effective_workflow = _resolve_album_workflow(payload, current_user, db)
    _ensure_album_create_allowed(circle, current_user, db)
    team_payload = AlbumTeamUpdate(
        mastering_engineer_id=payload.mastering_engineer_id,
        member_ids=payload.member_ids,
    )
    album_data = payload.model_dump(
        exclude={
            "genres",
            "workflow_config",
            "workflow_template_id",
            "mastering_engineer_id",
            "member_ids",
            "deadline",
            "phase_deadlines",
        }
    )
    genres = payload.genres
    album = Album(**album_data, producer_id=current_user.id)
    album.circle_name = payload.circle_name or (circle.name if circle else album.circle_name)
    album.deadline = payload.deadline
    album.phase_deadlines = (
        json.dumps(payload.phase_deadlines, ensure_ascii=False)
        if payload.phase_deadlines
        else None
    )
    if genres:
        album.genres = json.dumps(genres, ensure_ascii=False)
    album.workflow_config = json.dumps(effective_workflow, ensure_ascii=False)
    if workflow_template is not None:
        album.workflow_template_id = workflow_template.id

    mastering_engineer_id, desired_member_ids = _validate_album_team_payload(
        album, team_payload, current_user, db
    )
    db.add(album)
    db.flush()
    _apply_album_team_changes(album, mastering_engineer_id, desired_member_ids, db)
    db.commit()
    db.refresh(album)
    return _read_album_with_summary(album, db, current_user)


@router.get("", response_model=list[AlbumRead])
def list_albums(
    include_archived: bool = Query(False),
    archived_only: bool = Query(False),
    search: str | None = Query(default=None),
    scope: AlbumScope = Query("all"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[AlbumRead]:
    stmt = select(Album).order_by(Album.id)
    if scope != "all":
        stmt = stmt.where(album_scope_condition(scope, current_user.id))
    if archived_only:
        stmt = stmt.where(Album.archived_at.isnot(None))
    elif not include_archived:
        stmt = stmt.where(Album.archived_at.is_(None))
    if search:
        pattern = f"%{search}%"
        stmt = stmt.where(Album.title.ilike(pattern) | Album.description.ilike(pattern))
    albums = list(db.scalars(stmt).all())
    visible_albums = albums
    viewer_manager_by_album_id: dict[int, bool] = {}
    if current_user.is_admin:
        viewer_manager_by_album_id = {
            album.id: is_album_manager(album, current_user, db) for album in visible_albums
        }
    else:
        members_by_album = get_all_album_member_ids(db)
        visible_albums = []
        for album in albums:
            member_ids = members_by_album.get(album.id, set())
            viewer_is_manager = is_album_manager(album, current_user, db)
            if current_user.id in {album.producer_id, album.mastering_engineer_id} | member_ids or viewer_is_manager:
                visible_albums.append(album)
                viewer_manager_by_album_id[album.id] = viewer_is_manager
    summaries = _build_album_stats_summary_map(visible_albums, db, current_user)
    return [
        _album_to_read(
            album,
            db,
            current_user=current_user,
            viewer_is_album_manager=viewer_manager_by_album_id.get(album.id),
            summary=summaries.get(album.id),
        )
        for album in visible_albums
    ]


@router.get("/{album_id}", response_model=AlbumRead)
def get_album(
    album_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> AlbumRead:
    album = db.get(Album, album_id)
    if album is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Album not found.")
    ensure_album_visibility(album, current_user, db)
    return _read_album_with_summary(album, db, current_user)


@router.patch("/{album_id}/audio-specs", response_model=AlbumRead)
def update_album_audio_specs(
    album_id: int,
    background_tasks: BackgroundTasks,
    payload: AudioSpecs,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> AlbumRead:
    album = db.get(Album, album_id)
    if album is None:
        raise HTTPException(status_code=404, detail="Album not found.")
    if current_user.id != album.mastering_engineer_id and not is_album_manager(album, current_user, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the assigned mastering engineer or an album manager can edit audio specifications.",
        )
    album.audio_specs = payload.model_dump_json()
    db.commit()
    db.refresh(album)
    for track in album.tracks:
        broadcast_track_updated(background_tasks, track.id)
    return _read_album_with_summary(album, db, current_user)


@router.patch("/{album_id}/team", response_model=AlbumRead)
def update_album_team(
    album_id: int,
    payload: AlbumTeamUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> AlbumRead:
    album = ensure_album_manager(album_id, current_user, db)
    mastering_engineer_id, desired_member_ids = _validate_album_team_payload(
        album, payload, current_user, db
    )
    _apply_album_team_changes(album, mastering_engineer_id, desired_member_ids, db)
    db.commit()
    db.refresh(album)
    return _read_album_with_summary(album, db, current_user)


@router.delete("/{album_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove_album_member(
    album_id: int,
    user_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> None:
    album = db.get(Album, album_id)
    if album is None:
        raise HTTPException(status_code=404, detail="Album not found.")
    require_album_manager(album, current_user, db)
    if user_id == album.producer_id:
        raise HTTPException(status_code=400, detail="Cannot remove the album producer.")
    if user_id == current_user.id:
        raise HTTPException(status_code=400, detail="Cannot remove yourself. Use the leave endpoint instead.")

    member = db.execute(
        select(AlbumMember).where(
            AlbumMember.album_id == album_id,
            AlbumMember.user_id == user_id,
        )
    ).scalar_one_or_none()
    if member is None:
        raise HTTPException(status_code=404, detail="Member not found in this album.")

    if album.mastering_engineer_id == user_id:
        album.mastering_engineer_id = None
    db.delete(member)
    db.commit()


@router.post("/{album_id}/leave", status_code=status.HTTP_204_NO_CONTENT)
def leave_album(
    album_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> None:
    album = db.get(Album, album_id)
    if album is None:
        raise HTTPException(status_code=404, detail="Album not found.")
    if current_user.id == album.producer_id:
        raise HTTPException(
            status_code=400,
            detail="The album producer cannot leave. Transfer ownership or archive the album instead.",
        )

    member = db.execute(
        select(AlbumMember).where(
            AlbumMember.album_id == album_id,
            AlbumMember.user_id == current_user.id,
        )
    ).scalar_one_or_none()
    if member is None:
        raise HTTPException(status_code=404, detail="You are not a member of this album.")

    if album.mastering_engineer_id == current_user.id:
        album.mastering_engineer_id = None
    db.delete(member)
    db.commit()


@router.post("/{album_id}/members/sync-circle", response_model=AlbumCircleSyncResponse)
def sync_circle_members_to_album(
    album_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> AlbumCircleSyncResponse:
    """Add all current members of the album's circle to this album in one click."""
    album = ensure_album_manager(album_id, current_user, db)
    if album.circle_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Album does not belong to a circle.",
        )

    circle_member_ids = set(
        db.scalars(
            select(CircleMember.user_id).where(CircleMember.circle_id == album.circle_id)
        ).all()
    )
    circle_owner_id = db.scalar(
        select(Circle.created_by).where(Circle.id == album.circle_id)
    )
    if circle_owner_id is not None:
        circle_member_ids.add(circle_owner_id)

    existing_member_ids = {m.user_id for m in album.members}
    missing_ids = sorted(circle_member_ids - existing_member_ids)
    added_count = 0
    if missing_ids:
        res = db.execute(
            sqlite_insert(AlbumMember)
            .values([{"album_id": album.id, "user_id": uid} for uid in missing_ids])
            .on_conflict_do_nothing(index_elements=["album_id", "user_id"])
        )
        added_count = res.rowcount if res.rowcount is not None and res.rowcount >= 0 else 0
        db.commit()
        db.expire(album, ["members"])
        db.refresh(album)

    return AlbumCircleSyncResponse(
        added_count=added_count,
        total_member_count=len(album.members),
        album=_read_album_with_summary(album, db, current_user),
    )


@router.patch("/{album_id}/deadlines", response_model=AlbumRead)
def update_deadlines(
    album_id: int,
    payload: AlbumDeadlineUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> AlbumRead:
    album = ensure_album_manager(album_id, current_user, db)
    album.deadline = payload.deadline
    album.phase_deadlines = (
        json.dumps(payload.phase_deadlines, ensure_ascii=False)
        if payload.phase_deadlines
        else None
    )
    db.commit()
    db.refresh(album)
    return _read_album_with_summary(album, db, current_user)


@router.patch("/{album_id}/metadata", response_model=AlbumRead)
def update_album_metadata(
    album_id: int,
    payload: AlbumMetadataUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> AlbumRead:
    album = ensure_album_manager(album_id, current_user, db)
    updated_fields = payload.model_fields_set
    if "title" in updated_fields and payload.title is not None:
        album.title = payload.title
    if "description" in updated_fields:
        album.description = payload.description
    if "release_date" in updated_fields:
        album.release_date = payload.release_date
    if "catalog_number" in updated_fields:
        album.catalog_number = payload.catalog_number
    if "circle_name" in updated_fields:
        album.circle_name = payload.circle_name
    if "quick_followup_enabled" in updated_fields and payload.quick_followup_enabled is not None:
        album.quick_followup_enabled = payload.quick_followup_enabled
    if "auto_add_circle_members" in updated_fields and payload.auto_add_circle_members is not None:
        album.auto_add_circle_members = payload.auto_add_circle_members
    if "genres" in updated_fields:
        album.genres = json.dumps(payload.genres, ensure_ascii=False) if payload.genres else None
    db.commit()
    db.refresh(album)
    return _read_album_with_summary(album, db, current_user)


@router.post("/{album_id}/cover", response_model=AlbumRead)
async def upload_album_cover(
    album_id: int,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> AlbumRead:
    album = ensure_album_manager(album_id, current_user, db)

    if file.content_type not in ALLOWED_IMAGE_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only JPEG, PNG, WebP, and GIF images are allowed.",
        )

    ext = Path(file.filename).suffix.lower() if file.filename else ".jpg"
    if ext not in ALLOWED_IMAGE_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported image extension: {ext}",
        )
    filename = f"{album_id}_{uuid.uuid4().hex}{ext}"
    cover_dir = settings.get_upload_path() / "covers"
    cover_dir.mkdir(parents=True, exist_ok=True)

    dest = cover_dir / filename
    await stream_upload(file, dest, MAX_ALBUM_COVER_UPLOAD_SIZE)

    # Remove old cover file
    if album.cover_image:
        old_path = settings.get_upload_path() / album.cover_image
        if old_path.exists():
            old_path.unlink(missing_ok=True)

    album.cover_image = f"covers/{filename}"
    db.commit()
    db.refresh(album)
    return _read_album_with_summary(album, db, current_user)


@router.get("/{album_id}/stats", response_model=AlbumStats)
def get_album_stats(
    album_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> AlbumStats:
    album = db.get(Album, album_id)
    if album is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Album not found.")
    ensure_album_visibility(album, current_user, db)
    return _build_album_stats_summary_map([album], db, current_user)[album.id]


@router.get("/{album_id}/activity", response_model=list[WorkflowEventRead])
def get_album_activity(
    album_id: int,
    event_type: str | None = Query(default=None),
    limit: int = Query(default=30, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[WorkflowEventRead]:
    album = db.get(Album, album_id)
    if album is None:
        raise HTTPException(status_code=404, detail="Album not found.")
    ensure_album_visibility(album, current_user, db)

    events: list[WorkflowEventRead] = []
    visible_offset = 0
    for _, event_read in _iter_visible_album_events(
        [album], {album_id}, db, current_user, event_type=event_type,
    ):
        if visible_offset < offset:
            visible_offset += 1
            continue
        events.append(event_read)
        if len(events) >= limit:
            break
    return events


@router.get("/{album_id}/tracks", response_model=list[TrackRead])
def list_album_tracks(
    album_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[TrackRead]:
    album = db.get(Album, album_id)
    if album is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Album not found.")
    ensure_album_visibility(album, current_user, db)

    filters = [
        Track.album_id == album_id,
        Track.archived_at.is_(None),
        Track.status != TrackStatus.REJECTED,
    ]
    viewer_is_album_manager = is_album_manager(album, current_user, db)
    is_privileged = current_user.id == album.mastering_engineer_id or viewer_is_album_manager
    if not is_privileged and not is_album_completed(db, album_id):
        composer_track_ids = select(TrackComposer.track_id).where(TrackComposer.user_id == current_user.id)
        filters.append(
            (Track.id.in_(composer_track_ids)) | (Track.peer_reviewer_id == current_user.id)
        )

    tracks = list(db.scalars(
        select(Track).where(*filters)
        .order_by(Track.track_number.asc().nulls_last(), Track.id)
    ).all())
    return [
        build_track_read(track, current_user, album, db=db, viewer_is_album_manager=viewer_is_album_manager)
        for track in tracks
    ]


@router.get("/{album_id}/archived-tracks", response_model=list[TrackRead])
def list_archived_tracks(
    album_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[TrackRead]:
    album = db.get(Album, album_id)
    if album is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Album not found.")
    ensure_album_visibility(album, current_user, db)
    viewer_is_album_manager = is_album_manager(album, current_user, db)
    if not viewer_is_album_manager and not has_admin_role(current_user, "viewer"):
        raise HTTPException(status_code=403, detail="Only the album producer can view archived tracks.")

    tracks = list(db.scalars(
        select(Track).where(
            Track.album_id == album_id,
            Track.archived_at.isnot(None),
        )
        .order_by(Track.archived_at.desc())
    ).all())
    return [
        build_track_read(track, current_user, album, db=db, viewer_is_album_manager=viewer_is_album_manager)
        for track in tracks
    ]


@router.patch("/{album_id}/track-order", response_model=list[TrackRead])
def reorder_tracks(
    album_id: int,
    payload: TrackOrderUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[TrackRead]:
    album = ensure_album_manager(album_id, current_user, db)
    viewer_is_album_manager = True

    tracks = list(db.scalars(select(Track).where(Track.album_id == album_id)).all())
    track_map = {t.id: t for t in tracks}
    for i, tid in enumerate(payload.track_ids, 1):
        if tid not in track_map:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Track {tid} not in this album.")
        track_map[tid].track_number = i
    for t in tracks:
        if t.id not in payload.track_ids:
            t.track_number = None
    db.commit()
    for t in tracks:
        db.refresh(t)
    ordered = sorted(tracks, key=lambda x: (x.track_number is None, x.track_number or 0, x.id))
    return [
        build_track_read(t, current_user, album, db=db, viewer_is_album_manager=viewer_is_album_manager)
        for t in ordered
    ]


@router.get("/{album_id}/webhook", response_model=WebhookConfig)
def get_webhook_config(
    album_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> WebhookConfig:
    album = ensure_album_manager(album_id, current_user, db)
    if album.webhook_config:
        config = json.loads(album.webhook_config)
        return WebhookConfig(**config)
    return WebhookConfig()


@router.patch("/{album_id}/webhook", response_model=WebhookConfig)
def update_webhook_config(
    album_id: int,
    payload: WebhookConfig,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> WebhookConfig:
    album = ensure_album_manager(album_id, current_user, db)
    album.webhook_config = json.dumps(payload.model_dump())
    db.commit()
    db.refresh(album)
    return WebhookConfig(**payload.model_dump())


@router.post("/{album_id}/webhook/test")
async def test_webhook(
    album_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict[str, bool]:
    album = ensure_album_manager(album_id, current_user, db)
    if not album.webhook_config:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="No webhook configured.")
    config = json.loads(album.webhook_config)
    if not config.get("url"):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="No webhook URL configured.")
    payload = build_webhook_payload("test", "Webhook Test", f"Test from album: {album.title}", album_id=album.id)
    success = await post_webhook(
        config["url"], payload, db=db, album_id=album.id, event_type="test",
        webhook_type=config.get("type", "generic"),
        webhook_secret=config.get("secret", ""),
        feishu_app_id=config.get("app_id", ""),
        feishu_app_secret=config.get("app_secret", ""),
    )
    return {"success": success}


@router.get("/{album_id}/webhook/deliveries", response_model=list[WebhookDeliveryRead])
def get_webhook_deliveries(
    album_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[WebhookDeliveryRead]:
    album = ensure_album_manager(album_id, current_user, db)
    from app.models.webhook_delivery import WebhookDelivery
    records = (
        db.query(WebhookDelivery)
        .filter(WebhookDelivery.album_id == album_id)
        .order_by(WebhookDelivery.id.desc())
        .limit(50)
        .all()
    )
    return [WebhookDeliveryRead.model_validate(r) for r in records]


@router.get("/{album_id}/workflow", response_model=WorkflowConfigSchema)
def get_workflow_config(
    album_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> WorkflowConfigSchema:
    album = db.get(Album, album_id)
    if album is None:
        raise HTTPException(status_code=404, detail="Album not found.")
    ensure_album_visibility(album, current_user, db)
    return annotate_workflow_step_metadata(
        WorkflowConfigSchema(**json.loads(album.workflow_config))
    )


@router.put("/{album_id}/workflow", response_model=dict)
def update_workflow_config(
    album_id: int,
    payload: WorkflowConfigSchema,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    album = ensure_album_manager(album_id, current_user, db)

    old_config = parse_workflow_config(album)
    new_config = payload.model_dump()
    validate_circle_workflow_user_scope(new_config, db, album.circle_id, album=album)

    album.workflow_config = json.dumps(new_config, ensure_ascii=False)
    migrations = migrate_tracks_on_workflow_change(db, album, old_config, new_config, background_tasks)

    db.commit()
    db.refresh(album)
    return {"ok": True, "migrations": migrations}


# ---------------------------------------------------------------------------
# Album export – SSE progress stream + temp-file download
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ExportArtifact:
    album_id: int
    file_path: str
    created_at: float
    allow_mastering_engineer: bool = False
    filename_suffix: str = ""


_export_temp_store: dict[str, ExportArtifact] = {}
_export_temp_store_lock = Lock()
_EXPORT_TTL_SECONDS = 600  # 10 minutes


def _cleanup_expired_exports() -> None:
    now = time.time()
    with _export_temp_store_lock:
        expired = [
            (download_id, artifact)
            for download_id, artifact in _export_temp_store.items()
            if now - artifact.created_at > _EXPORT_TTL_SECONDS
        ]
        for download_id, _ in expired:
            _export_temp_store.pop(download_id, None)
    for _, artifact in expired:
        Path(artifact.file_path).unlink(missing_ok=True)


def _resolve_delivery_file(delivery, upload_dir: Path) -> tuple[Path, bool]:
    """Resolve a MasterDelivery to a local file path.

    Returns (path, is_temp).  When ``is_temp`` is True the caller must
    delete the file after use.
    """
    if delivery.storage_backend == "r2":
        from app.services.r2 import download_to_temp
        return download_to_temp(delivery.file_path), True

    file_path = Path(delivery.file_path)
    if not file_path.is_absolute():
        file_path = upload_dir / file_path.name
    return file_path, False


def _sse_event(data: dict) -> str:
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


def _build_export_content_disposition(
    album_title: str,
    album_id: int,
    filename_suffix: str,
) -> str:
    """Build an RFC 5987 Content-Disposition header safe for CJK and special chars."""
    cleaned = re.sub(r'[\x00-\x1f\x7f";/\\]+', "", album_title or "")
    utf8_name = re.sub(r"\s+", " ", cleaned).strip()
    if not utf8_name or utf8_name in {".", ".."}:
        utf8_name = f"album_{album_id}"

    ascii_cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", utf8_name).strip("._-")
    ascii_name = ascii_cleaned or f"album_{album_id}"
    safe_suffix = re.sub(r"[^A-Za-z0-9._-]+", "", filename_suffix or "")

    ascii_filename = f"{ascii_name}{safe_suffix}.zip"
    utf8_filename = f"{utf8_name}{safe_suffix}.zip"
    return (
        f'attachment; filename="{ascii_filename}"; '
        f"filename*=UTF-8''{quote(utf8_filename, safe='')}"
    )


@router.get("/{album_id}/export/stream")
async def export_album_stream(
    album_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """SSE endpoint that exports album tracks with metadata, streaming progress."""
    album = ensure_album_manager(album_id, current_user, db)

    completed_tracks = list(
        db.scalars(
            select(Track)
            .where(Track.album_id == album_id, Track.status == TrackStatus.COMPLETED)
            .order_by(Track.track_number.asc().nulls_last(), Track.id)
        ).all()
    )

    if not completed_tracks:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No completed tracks to export.",
        )

    # Pre-load album metadata needed inside the generator
    album_title = album.title
    album_circle_name = album.circle_name
    album_cover_image = album.cover_image
    album_release_date = album.release_date
    album_genres_raw = album.genres
    album_catalog_number = album.catalog_number

    # Parse genres (JSON array string)
    genres_str: str | None = None
    if album_genres_raw:
        try:
            genres_list = json.loads(album_genres_raw)
            if isinstance(genres_list, list) and genres_list:
                genres_str = "; ".join(str(g) for g in genres_list)
        except (json.JSONDecodeError, TypeError):
            pass

    release_date_str: str | None = None
    if album_release_date:
        release_date_str = str(album_release_date.year)

    # Pre-load cover image bytes
    cover_data: bytes | None = None
    if album_cover_image:
        cover_path = settings.get_upload_path() / album_cover_image
        if cover_path.exists():
            cover_data = cover_path.read_bytes()

    # Snapshot track data to avoid lazy-load issues inside the async generator
    track_snapshots: list[dict] = []
    for track in completed_tracks:
        delivery = latest_current_cycle_master_delivery(track)
        if delivery is None or delivery.delivery_kind != "file" or not delivery.file_path:
            continue
        track_snapshots.append({
            "title": track.title,
            "artist": track.artist,
            "track_number": track.track_number,
            "duration": track.duration,
            "bpm": track.bpm,
            "delivery_file_path": delivery.file_path,
            "delivery_storage_backend": delivery.storage_backend,
        })

    total_tracks = len(track_snapshots)
    upload_dir = settings.get_upload_path()

    async def event_generator() -> AsyncGenerator[str, None]:
        from app.services.audio import embed_audio_metadata

        yield _sse_event({"type": "start", "total": total_tracks})

        _cleanup_expired_exports()

        manifest_entries: list[dict] = []
        temp_files: list[Path] = []
        # Collect (zip_name, local_path, is_temp) for building the ZIP at the end
        zip_entries: list[tuple[str, Path, bool]] = []

        try:
            for idx, snap in enumerate(track_snapshots):
                num = snap["track_number"] or 0
                safe_title = snap["title"].replace("/", "_").replace("\\", "_")
                safe_artist = snap["artist"].replace("/", "_").replace("\\", "_")

                # --- Step 1: resolve file ---
                step = "downloading" if snap["delivery_storage_backend"] == "r2" else "reading"
                yield _sse_event({
                    "type": "track_progress",
                    "index": idx + 1,
                    "total": total_tracks,
                    "title": snap["title"],
                    "step": step,
                })

                class _FakeDelivery:
                    file_path = snap["delivery_file_path"]
                    storage_backend = snap["delivery_storage_backend"]

                try:
                    src_path, is_temp_src = await asyncio.to_thread(
                        _resolve_delivery_file, _FakeDelivery(), upload_dir
                    )
                except Exception:
                    logger.warning("Failed to resolve file for track %s", snap["title"], exc_info=True)
                    yield _sse_event({
                        "type": "track_skipped",
                        "index": idx + 1,
                        "total": total_tracks,
                        "title": snap["title"],
                    })
                    continue

                if not src_path.exists():
                    yield _sse_event({
                        "type": "track_skipped",
                        "index": idx + 1,
                        "total": total_tracks,
                        "title": snap["title"],
                    })
                    continue

                # --- Step 2: copy to temp + embed metadata ---
                yield _sse_event({
                    "type": "track_progress",
                    "index": idx + 1,
                    "total": total_tracks,
                    "title": snap["title"],
                    "step": "metadata",
                })

                ext = src_path.suffix
                zip_name = f"{num:02d} - {safe_artist} - {safe_title}{ext}"

                if is_temp_src:
                    # Already a temp copy (R2) – embed in-place
                    work_path = src_path
                    temp_files.append(work_path)
                else:
                    # Local original – copy to temp to avoid mutating the source
                    import shutil
                    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=ext)
                    tmp.close()
                    work_path = Path(tmp.name)
                    await asyncio.to_thread(shutil.copy2, str(src_path), str(work_path))
                    temp_files.append(work_path)

                await asyncio.to_thread(
                    embed_audio_metadata,
                    work_path,
                    title=snap["title"],
                    artist=snap["artist"],
                    album=album_title,
                    album_artist=album_circle_name,
                    track_number=snap["track_number"],
                    total_tracks=total_tracks,
                    genre=genres_str,
                    date=release_date_str,
                    catalog_number=album_catalog_number,
                    cover_data=cover_data,
                )

                zip_entries.append((zip_name, work_path, is_temp_src or (work_path in temp_files)))
                manifest_entries.append({
                    "track_number": num,
                    "title": snap["title"],
                    "artist": snap["artist"],
                    "duration": snap["duration"],
                    "bpm": snap["bpm"],
                    "file": zip_name,
                })

                yield _sse_event({
                    "type": "track_done",
                    "index": idx + 1,
                    "total": total_tracks,
                    "title": snap["title"],
                })

            # --- Step 3: build ZIP ---
            yield _sse_event({"type": "zipping", "total": total_tracks})

            def _build_zip() -> str:
                download_id = uuid.uuid4().hex
                tmp_path = Path(tempfile.gettempdir()) / f"export_{download_id}.zip"
                try:
                    with zipfile.ZipFile(
                        tmp_path,
                        "w",
                        compression=zipfile.ZIP_STORED,
                        allowZip64=True,
                    ) as zf:
                        for zip_name, local_path, _ in zip_entries:
                            zf.write(str(local_path), zip_name)
                        manifest = json.dumps(
                            {"album": album_title, "tracks": manifest_entries},
                            indent=2,
                            ensure_ascii=False,
                        )
                        zf.writestr(
                            "manifest.json",
                            manifest,
                            compress_type=zipfile.ZIP_DEFLATED,
                        )
                except Exception:
                    tmp_path.unlink(missing_ok=True)
                    raise

                artifact = ExportArtifact(
                    album_id=album_id,
                    file_path=str(tmp_path),
                    created_at=time.time(),
                )
                with _export_temp_store_lock:
                    _export_temp_store[download_id] = artifact
                return download_id

            download_id = await asyncio.to_thread(_build_zip)

            yield _sse_event({
                "type": "complete",
                "download_id": download_id,
                "total": total_tracks,
                "processed": len(zip_entries),
            })
        except Exception:
            logger.error("Export stream error for album %s", album_id, exc_info=True)
            yield _sse_event({"type": "error", "message": "Export failed unexpectedly."})
        finally:
            # Clean up all temp working copies
            for _, local_path, is_temp in zip_entries:
                if is_temp:
                    Path(local_path).unlink(missing_ok=True)
            for p in temp_files:
                p.unlink(missing_ok=True)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/{album_id}/export-sources/stream")
async def export_album_sources_stream(
    album_id: int,
    track_ids: list[int] | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """SSE endpoint for mastering engineers and album managers to batch-export raw source audio."""
    album = db.get(Album, album_id)
    if album is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Album not found.")
    if not (is_album_manager(album, current_user, db) or current_user.id == album.mastering_engineer_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the album manager or mastering engineer can export source files.",
        )

    config = parse_workflow_config(album)
    all_tracks = list(
        db.scalars(
            select(Track)
            .options(selectinload(Track.source_versions))
            .where(
                Track.album_id == album_id,
                Track.archived_at.is_(None),
                Track.status != TrackStatus.REJECTED,
            )
            .order_by(Track.track_number.asc().nulls_last(), Track.id)
        ).all()
    )

    if track_ids is not None:
        selected_set = set(track_ids)
        candidate_tracks = [t for t in all_tracks if t.id in selected_set]
    else:
        candidate_tracks = []
        for t in all_tracks:
            step = get_current_step(config, t)
            if (step is not None and target_is_mastering_related(step)) or t.status in {
                "mastering",
                "mastering_revision",
                TrackStatus.FINAL_REVIEW.value,
            }:
                candidate_tracks.append(t)

    track_snapshots: list[dict] = []
    for track in candidate_tracks:
        file_path = track.file_path
        storage_backend = track.storage_backend or "local"
        if not file_path:
            for sv in reversed(track.source_versions):
                if sv.source_kind == "file" and sv.file_path:
                    file_path = sv.file_path
                    storage_backend = sv.storage_backend or "local"
                    break
        if not file_path:
            continue
        track_snapshots.append({
            "track_id": track.id,
            "title": track.title,
            "artist": track.artist,
            "track_number": track.track_number,
            "version": track.version,
            "status": track.status,
            "mastering_notes": track.mastering_notes,
            "file_path": file_path,
            "storage_backend": storage_backend,
        })

    if not track_snapshots:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No playable source files to export.",
        )

    album_title = album.title
    total_tracks = len(track_snapshots)
    upload_dir = settings.get_upload_path()

    async def event_generator() -> AsyncGenerator[str, None]:
        yield _sse_event({"type": "start", "total": total_tracks})
        _cleanup_expired_exports()

        manifest_entries: list[dict] = []
        zip_entries: list[tuple[str, Path, bool]] = []
        used_names: set[str] = set()

        try:
            for idx, snap in enumerate(track_snapshots):
                num = snap["track_number"] or (idx + 1)
                safe_title = snap["title"].replace("/", "_").replace("\\", "_")
                step_label = "downloading" if snap["storage_backend"] == "r2" else "reading"
                yield _sse_event({
                    "type": "track_progress",
                    "index": idx + 1,
                    "total": total_tracks,
                    "title": snap["title"],
                    "step": step_label,
                })

                class _FakeSource:
                    file_path = snap["file_path"]
                    storage_backend = snap["storage_backend"]

                try:
                    src_path, is_temp_src = await asyncio.to_thread(
                        _resolve_delivery_file, _FakeSource(), upload_dir
                    )
                except Exception:
                    logger.warning("Failed to resolve source file for track %s", snap["title"], exc_info=True)
                    yield _sse_event({
                        "type": "track_skipped",
                        "index": idx + 1,
                        "total": total_tracks,
                        "title": snap["title"],
                    })
                    continue

                if not src_path.exists():
                    yield _sse_event({
                        "type": "track_skipped",
                        "index": idx + 1,
                        "total": total_tracks,
                        "title": snap["title"],
                    })
                    continue

                ext = src_path.suffix
                base_name = f"{num:02d}_{safe_title}_v{snap['version']}"
                zip_name = f"{base_name}{ext}"
                suffix_counter = 2
                while zip_name in used_names:
                    zip_name = f"{base_name}_{suffix_counter}{ext}"
                    suffix_counter += 1
                used_names.add(zip_name)

                zip_entries.append((zip_name, src_path, is_temp_src))
                manifest_entries.append({
                    "track_id": snap["track_id"],
                    "track_number": snap["track_number"],
                    "title": snap["title"],
                    "artist": snap["artist"],
                    "version": snap["version"],
                    "status": snap["status"],
                    "mastering_notes": snap["mastering_notes"],
                    "file": zip_name,
                })

                yield _sse_event({
                    "type": "track_done",
                    "index": idx + 1,
                    "total": total_tracks,
                    "title": snap["title"],
                })

            yield _sse_event({"type": "zipping", "total": total_tracks})

            def _build_zip() -> str:
                download_id = uuid.uuid4().hex
                tmp_path = Path(tempfile.gettempdir()) / f"export_{download_id}.zip"
                try:
                    with zipfile.ZipFile(
                        tmp_path,
                        "w",
                        compression=zipfile.ZIP_STORED,
                        allowZip64=True,
                    ) as zf:
                        for zip_name, local_path, _ in zip_entries:
                            zf.write(str(local_path), zip_name)
                        manifest = json.dumps(
                            {"album": album_title, "kind": "sources", "tracks": manifest_entries},
                            indent=2,
                            ensure_ascii=False,
                        )
                        zf.writestr(
                            "manifest.json",
                            manifest,
                            compress_type=zipfile.ZIP_DEFLATED,
                        )
                except Exception:
                    tmp_path.unlink(missing_ok=True)
                    raise

                artifact = ExportArtifact(
                    album_id=album_id,
                    file_path=str(tmp_path),
                    created_at=time.time(),
                    allow_mastering_engineer=True,
                    filename_suffix="_sources",
                )
                with _export_temp_store_lock:
                    _export_temp_store[download_id] = artifact
                return download_id

            download_id = await asyncio.to_thread(_build_zip)
            yield _sse_event({
                "type": "complete",
                "download_id": download_id,
                "total": total_tracks,
                "processed": len(zip_entries),
            })
        except Exception:
            logger.error("Source export stream error for album %s", album_id, exc_info=True)
            yield _sse_event({"type": "error", "message": "Source export failed unexpectedly."})
        finally:
            for _, local_path, is_temp in zip_entries:
                if is_temp:
                    Path(local_path).unlink(missing_ok=True)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/{album_id}/export/download/{download_id}")
async def export_album_download(
    album_id: int,
    download_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Download a completed export ZIP by its temporary download ID."""
    album = db.get(Album, album_id)
    if album is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Album not found.")
    _cleanup_expired_exports()

    is_manager = is_album_manager(album, current_user, db)
    is_me = current_user.id == album.mastering_engineer_id
    if not (is_manager or is_me):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to download this export.",
        )

    with _export_temp_store_lock:
        artifact = _export_temp_store.get(download_id)
        if artifact is None or artifact.album_id != album_id:
            raise HTTPException(status_code=404, detail="Export not found or expired.")
        if not is_manager and not artifact.allow_mastering_engineer:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only album managers can download master exports.",
            )

        file_path = artifact.file_path
        filename_suffix = artifact.filename_suffix
        if not Path(file_path).exists():
            _export_temp_store.pop(download_id, None)
            raise HTTPException(status_code=404, detail="Export file not found.")

        _export_temp_store.pop(download_id, None)

    try:
        content_disposition = _build_export_content_disposition(
            album.title, album_id, filename_suffix
        )

        async def _stream_and_cleanup():
            try:
                with open(file_path, "rb") as f:
                    while chunk := f.read(64 * 1024):
                        yield chunk
            finally:
                Path(file_path).unlink(missing_ok=True)

        return StreamingResponse(
            _stream_and_cleanup(),
            media_type="application/zip",
            headers={"Content-Disposition": content_disposition},
        )
    except Exception:
        Path(file_path).unlink(missing_ok=True)
        raise


@router.post("/{album_id}/archive", response_model=AlbumRead)
def archive_album(
    album_id: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> AlbumRead:
    album = ensure_album_manager(album_id, current_user, db)
    if album.archived_at is not None:
        raise HTTPException(status_code=409, detail="Album is already archived.")
    album.archived_at = datetime.now(timezone.utc)
    member_ids = list(get_album_member_ids(db, album.id))
    notify(
        db,
        member_ids,
        "album_archived",
        "专辑已归档",
        f"「{album.title}」已被制作人归档",
        album_id=album.id,
        background_tasks=background_tasks,
    )
    db.commit()
    db.refresh(album)
    return _read_album_with_summary(album, db, current_user)


@router.post("/{album_id}/restore", response_model=AlbumRead)
def restore_album(
    album_id: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> AlbumRead:
    album = db.get(Album, album_id)
    if album is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Album not found.")
    if not is_album_manager(album, current_user, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the album producer can restore albums.",
        )
    if album.archived_at is None:
        raise HTTPException(status_code=409, detail="Album is not archived.")
    album.archived_at = None
    member_ids = list(get_album_member_ids(db, album.id))
    notify(
        db,
        member_ids,
        "album_restored",
        "专辑已恢复",
        f"「{album.title}」已被制作人恢复",
        album_id=album.id,
        background_tasks=background_tasks,
    )
    db.commit()
    db.refresh(album)
    return _read_album_with_summary(album, db, current_user)
