import json
import math
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload
from starlette.datastructures import UploadFile as StarletteUploadFile

from app.config import settings
from app.circle_permissions import album_manager_user_ids, is_album_manager
from app.database import get_db
from app.models.album import Album
from app.models.comment import Comment
from app.models.comment_audio import CommentAudio
from app.models.edit_history import EditHistory
from app.models.comment_image import CommentImage
from app.models.issue_audio import IssueAudio
from app.models.issue_image import IssueImage
from app.services.audio import extract_audio_metadata
from app.models.issue import Issue, IssueMarker, IssuePhase, IssueSeverity, IssueStatus, MarkerType, issue_summary
from app.models.master_delivery import MasterDelivery
from app.models.stage_assignment import StageAssignment
from app.models.track import Track
from app.models.user import User
from app.notifications import notify
from app.realtime import broadcast_track_updated
from app.schemas.schemas import (
    CommentRead, CommentUpdate, EditHistoryRead, IssueBatchUpdate, IssueCreate, IssueDetail,
    IssueMarkerCreate, IssueRead, IssueUpdate,
    PresignedCommentAudioResponse, PresignedUploadResponse, RequestCommentAudioUploadParams,
)
from app.security import get_current_user, get_current_user_optional, get_user_from_token_param
from app.services.attachments import (
    ALLOWED_IMAGE_EXTENSIONS,
    ALLOWED_IMAGE_TYPES,
    AUDIO_MIME_MAP,
    IMAGE_EXT_MAP,
    parse_r2_audio_key_list,
    save_uploaded_audios,
    verify_r2_audio_keys,
)
from app.services.upload import stream_upload

from app.mentions import allowed_user_mention_ids
from app.services.track_queries import (
    current_master_delivery,
    current_source_version,
    engaged_assignment_status_clause,
    is_track_composer,
    is_track_composer_actor,
    log_track_event,
    next_issue_local_number,
    track_composer_actor_ids_for_notify,
    track_composer_actor_ordered_ids,
    track_composer_ids,
)
from app.track_permissions import (
    ensure_track_visibility,
    is_mastering_participant,
    issue_phase_requires_mastering_participant,
    issue_visible_to_user,
    peer_identity_anonymize_user_ids_for_viewer,
)
from app.track_serializers import build_comment_read, build_issue_detail_for_user, build_issue_read
from app.workflow_engine import (
    ASSIGNMENT_ACTIVE_STATUSES,
    get_steps,
    get_current_step,
    infer_issue_phase_for_step,
    parse_workflow_config,
    user_matches_role_or_assignment,
)

from app.config import ALLOWED_AUDIO_EXTENSIONS, ALLOWED_AUDIO_TYPES, MAX_AUDIOS_PER_UPLOAD

MAX_AUDIOS_PER_COMMENT = MAX_AUDIOS_PER_UPLOAD
MAX_AUDIOS_PER_ISSUE = MAX_AUDIOS_PER_UPLOAD
MAX_IMAGES_PER_ISSUE = 3

router = APIRouter(tags=["issues"])


def _is_submitter_hidden_issue_status(status_value: IssueStatus) -> bool:
    return status_value in {IssueStatus.PENDING_DISCUSSION, IssueStatus.INTERNAL_RESOLVED}


def _peer_anonymize_user_ids(
    db: Session,
    track: Track,
    viewer: User,
) -> set[int]:
    album = db.get(Album, track.album_id)
    if album is None:
        return set()
    return peer_identity_anonymize_user_ids_for_viewer(db, track, album, viewer)


def _album_for_track(track: Track, db: Session) -> Album:
    album = db.get(Album, track.album_id)
    if album is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Album not found.")
    return album


def _match_custom_step_phase(track: Track, album: Album, phase: str):
    """Return current custom workflow step if issue phase is valid.

    ``phase`` must match either the canonical phase mapped from step metadata
    or the step id itself.
    """
    config = parse_workflow_config(album)
    step = get_current_step(config, track)
    if step is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Track is in unknown workflow step.")

    expected_phase = infer_issue_phase_for_step(step)
    if phase not in {expected_phase, step.id}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Issue phase must match current workflow step ('{expected_phase}' or '{step.id}').",
        )
    return step


def _ensure_custom_issue_permission(track: Track, album: Album, user: User, phase: str, db: Session) -> str:
    step = _match_custom_step_phase(track, album, phase)
    phase = infer_issue_phase_for_step(step)
    if issue_phase_requires_mastering_participant(phase, album) and not is_mastering_participant(user, track, album):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only mastering participants can create issues for this step.")

    if not user_matches_role_or_assignment(user, album, track, step, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the assigned user can create issues for this step.",
        )

    return phase


def _infer_issue_phase_for_track(track: Track, album: Album) -> str:
    """Infer the canonical issue phase from the track's current workflow step."""
    config = parse_workflow_config(album)
    step = get_current_step(config, track)
    if step is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Track is in unknown workflow step.")
    return infer_issue_phase_for_step(step)


def _phase_reviewer_ids(issue: Issue, track: Track, album: Album, db: Session) -> set[int]:
    """Return all reviewer user IDs for the issue's own phase.

    Permissions are strictly resolved from ``issue.phase`` — never from the
    track's current workflow step — and exclude ``revision`` steps so entering
    a submitter revision step never grants reviewer or content-edit rights.
    StageAssignment is the source of truth for review steps; non-review phases
    resolve from album/step role metadata.
    """
    phase = issue.phase.value if isinstance(issue.phase, IssuePhase) else str(issue.phase)
    phase_aliases = {phase}
    if phase in {IssuePhase.PEER.value, "peer_review"}:
        phase_aliases.update({IssuePhase.PEER.value, "peer_review"})
    elif phase in {IssuePhase.PRODUCER.value, "producer_gate"}:
        phase_aliases.update({IssuePhase.PRODUCER.value, "producer_gate"})
    elif phase == IssuePhase.MASTERING.value:
        phase_aliases.add("mastering")
    elif phase == IssuePhase.FINAL_REVIEW.value:
        phase_aliases.add("final_review")

    config = parse_workflow_config(album)
    matching_steps = [
        step
        for step in get_steps(config)
        if step.type != "revision"
        and (step.id in phase_aliases or infer_issue_phase_for_step(step) in phase_aliases)
    ]

    # 1. Review steps: engaged StageAssignment rows are the source of truth.
    matching_review_stage_ids = [step.id for step in matching_steps if step.type == "review"]
    if not matching_review_stage_ids and not matching_steps and phase in {IssuePhase.PEER.value, "peer_review"}:
        matching_review_stage_ids = ["peer_review"]
    if matching_review_stage_ids:
        reviewer_ids = set(
            db.scalars(
                select(StageAssignment.user_id).where(
                    StageAssignment.track_id == track.id,
                    StageAssignment.stage_id.in_(matching_review_stage_ids),
                    engaged_assignment_status_clause(),
                )
            ).all()
        )
        if reviewer_ids:
            return reviewer_ids

    composer_ids = track_composer_ids(track, db)
    if not composer_ids and track.submitter_id is not None and not track.external_submitter_name:
        composer_ids = {track.submitter_id}

    explicit_assignees = {
        step.assignee_user_id
        for step in matching_steps
        if step.assignee_user_id is not None and step.assignee_user_id not in composer_ids
    }

    # 2. Producer / final_review phases or matching producer approval steps.
    if phase in {
        IssuePhase.PRODUCER.value,
        "producer_gate",
        IssuePhase.FINAL_REVIEW.value,
        "final_review",
    } or any(step.type == "approval" and step.assignee_role == "producer" for step in matching_steps):
        ids = set(album_manager_user_ids(db, album))
        ids.update(explicit_assignees)
        ids.discard(None)
        return ids

    # 3. Mastering phase.
    if phase == IssuePhase.MASTERING.value:
        ids = set(explicit_assignees)
        if album.mastering_engineer_id is not None:
            ids.add(album.mastering_engineer_id)
        ids.discard(None)
        return ids

    # 4. Legacy peer fallback without StageAssignment rows.
    if phase in {IssuePhase.PEER.value, "peer_review"}:
        ids = set(explicit_assignees)
        if track.peer_reviewer_id is not None:
            ids.add(track.peer_reviewer_id)
        ids.discard(None)
        return ids

    # 5. Custom non-revision step IDs stored directly in issue.phase.
    ids: set[int] = set()
    for step in matching_steps:
        if step.assignee_user_id is not None:
            if step.assignee_user_id not in composer_ids:
                ids.add(step.assignee_user_id)
            continue
        if step.assignee_role == "producer":
            ids.update(album_manager_user_ids(db, album))
        elif step.assignee_role == "mastering_engineer" and album.mastering_engineer_id is not None:
            ids.add(album.mastering_engineer_id)
        elif step.assignee_role == "peer_reviewer" and track.peer_reviewer_id is not None:
            ids.add(track.peer_reviewer_id)
        elif step.assignee_role.startswith("member:"):
            try:
                uid = int(step.assignee_role.split(":", 1)[1])
            except (ValueError, IndexError):
                uid = None
            if uid is not None and uid not in composer_ids:
                ids.add(uid)
    ids.discard(None)
    return ids


def _status_handler_ids(issue: Issue, track: Track, album: Album, db: Session) -> set[int]:
    if issue.phase == IssuePhase.FINAL_REVIEW.value:
        return {album.mastering_engineer_id} if album.mastering_engineer_id is not None else set()
    return _phase_reviewer_ids(issue, track, album, db)


def _ensure_issue_visible_to_user(issue: Issue, track: Track, user: User) -> None:
    if not issue_visible_to_user(issue, track, user):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Issue not found.")


def _ensure_comment_visible_to_user(comment: Comment, track: Track, user: User, db: Session) -> None:
    album = db.get(Album, track.album_id)
    if album and is_album_manager(album, user, db):
        return
    if comment.visibility == "internal" and is_track_composer(track, user.id, db):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Comment not found.")


def _ensure_issue_update_permission(issue: Issue, track: Track, album: Album, user: User, db: Session) -> None:
    reviewer_ids = _phase_reviewer_ids(issue, track, album, db)
    status_handler_ids = _status_handler_ids(issue, track, album, db)
    allowed = set(track_composer_actor_ordered_ids(track, album, db)) | {issue.author_id} | reviewer_ids | status_handler_ids
    allowed.discard(None)
    if user.id not in allowed:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You do not have permission to update this issue.")


def _ensure_issue_content_edit_permission(
    issue: Issue, track: Track, album: Album, user: User, db: Session
) -> None:
    reviewer_ids = _phase_reviewer_ids(issue, track, album, db)
    if user.id == issue.author_id or user.id in reviewer_ids:
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="You do not have permission to edit this issue's content or markers.",
    )


def _parse_markers_json(markers_json: str) -> list[IssueMarkerCreate]:
    try:
        markers_raw = json.loads(markers_json)
    except (ValueError, TypeError):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid markers JSON.",
        )

    if not isinstance(markers_raw, list):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="markers must be a JSON array.",
        )

    parsed: list[IssueMarkerCreate] = []
    for item in markers_raw:
        if not isinstance(item, dict):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Invalid marker data.",
            )
        try:
            parsed.append(IssueMarkerCreate.model_validate(item))
        except ValidationError:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Invalid marker data.",
            )
    return parsed


def _validate_and_normalize_markers(markers: list[IssueMarkerCreate]) -> list[IssueMarkerCreate]:
    normalized: list[IssueMarkerCreate] = []
    for marker in markers:
        if not math.isfinite(marker.time_start) or marker.time_start < 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="time_start must be a non-negative finite number.",
            )
        if marker.marker_type == MarkerType.RANGE:
            if marker.time_end is None:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="time_end is required for range markers.",
                )
            if not math.isfinite(marker.time_end) or marker.time_end <= marker.time_start:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="time_end must be greater than time_start.",
                )
            normalized.append(
                IssueMarkerCreate(
                    marker_type=MarkerType.RANGE,
                    time_start=marker.time_start,
                    time_end=marker.time_end,
                )
            )
        else:
            normalized.append(
                IssueMarkerCreate(
                    marker_type=MarkerType.POINT,
                    time_start=marker.time_start,
                    time_end=None,
                )
            )
    return normalized


def _serialize_marker_snapshot(
    markers: list[IssueMarker] | list[IssueMarkerCreate],
) -> list[dict[str, object]]:
    return [
        {
            "marker_type": m.marker_type.value if isinstance(m.marker_type, MarkerType) else str(m.marker_type),
            "time_start": m.time_start,
            "time_end": m.time_end,
        }
        for m in markers
    ]


def _validate_status_transition(
    issue: Issue,
    new_status: IssueStatus,
    track: Track,
    album: Album,
    user: User,
    db: Session,
) -> None:
    """Enforce role-based status transition rules.

    Submitter may:  open → resolved|disagreed (except final review)
    Status handler may: open → resolved|pending_discussion
                        pending_discussion → internal_resolved
                        resolved|disagreed → open
    Issue creator may:  pending_discussion|internal_resolved → open

    Final-review issue statuses are handled by the mastering engineer.
    """
    old = issue.status
    if old == new_status:
        return

    is_submitter = is_track_composer_actor(track, album, user.id, db)
    handler_ids = _status_handler_ids(issue, track, album, db)
    is_status_handler = user.id in handler_ids or (
        issue.phase != IssuePhase.FINAL_REVIEW.value and user.id == issue.author_id
    )

    # Submitter actions
    if (
        issue.phase != IssuePhase.FINAL_REVIEW.value
        and is_submitter
        and old == IssueStatus.OPEN
        and new_status in (IssueStatus.RESOLVED, IssueStatus.DISAGREED)
    ):
        return

    # Status handler actions
    if is_status_handler and old == IssueStatus.OPEN and new_status in (IssueStatus.RESOLVED, IssueStatus.PENDING_DISCUSSION):
        return
    is_creator = user.id == issue.author_id
    if (is_creator or is_status_handler) and old in (IssueStatus.PENDING_DISCUSSION, IssueStatus.INTERNAL_RESOLVED) and new_status == IssueStatus.OPEN:
        return
    if is_status_handler and old == IssueStatus.PENDING_DISCUSSION and new_status == IssueStatus.INTERNAL_RESOLVED:
        return
    if is_status_handler and old in (IssueStatus.RESOLVED, IssueStatus.DISAGREED) and new_status == IssueStatus.OPEN:
        return

    if old in (IssueStatus.PENDING_DISCUSSION, IssueStatus.INTERNAL_RESOLVED) and new_status == IssueStatus.OPEN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the issue creator or assigned reviewers can publish this reviewer-only issue.",
        )

    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You cannot perform this status transition.")


def _status_note_visibility(old_status: IssueStatus, new_status: IssueStatus) -> str:
    if _is_submitter_hidden_issue_status(old_status) or _is_submitter_hidden_issue_status(new_status):
        return "internal"
    return "public"


def _mention_context_for_visibility(visibility: str) -> str:
    return "issue_internal" if visibility == "internal" else "issue_public"


def _visible_issue_notification_user_ids(
    db: Session, issue: Issue, track: Track, user_ids: list[int],
) -> list[int]:
    if not user_ids or (
        not issue_phase_requires_mastering_participant(issue.phase, track.album)
        and issue.master_delivery_id is None
    ):
        return user_ids
    visible_ids = {
        user.id
        for user in db.scalars(select(User).where(User.id.in_(user_ids)))
        if issue_visible_to_user(issue, track, user)
    }
    return [user_id for user_id in user_ids if user_id in visible_ids]


def _notify_user_mentions(
    db: Session,
    user_ids: list[int],
    *,
    title: str,
    body: str,
    track: Track,
    issue: Issue,
    background_tasks: BackgroundTasks,
) -> None:
    user_ids = _visible_issue_notification_user_ids(db, issue, track, user_ids)
    if not user_ids:
        return
    notify(
        db,
        user_ids,
        "user_mentioned",
        title,
        body,
        related_track_id=track.id,
        related_issue_id=issue.id,
        background_tasks=background_tasks,
    )


@router.post(
    "/api/tracks/{track_id}/issues",
    response_model=IssueRead,
    status_code=status.HTTP_201_CREATED,
)
async def create_issue(
    track_id: int,
    background_tasks: BackgroundTasks,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> IssueRead:
    issue_title: str
    issue_description: str
    issue_phase: str | None
    severity_enum: IssueSeverity
    parsed_markers: list[IssueMarkerCreate]
    issue_visibility: str = "public"
    visibility_provided = False
    audios: list[StarletteUploadFile] = []
    images: list[StarletteUploadFile] = []
    audio_object_keys: str | None = None
    audio_original_filenames: str | None = None

    content_type = (request.headers.get("content-type") or "").lower()
    if content_type.startswith("application/json"):
        try:
            raw_json = await request.json()
            payload = IssueCreate.model_validate(raw_json)
        except ValidationError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=jsonable_encoder(exc.errors()),
            )
        except Exception:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Invalid request body.",
            )

        issue_title = payload.title
        issue_description = payload.description
        issue_phase = payload.phase
        severity_enum = payload.severity
        parsed_markers = payload.markers
        issue_visibility = payload.visibility
        visibility_provided = isinstance(raw_json, dict) and "visibility" in raw_json
    else:
        form = await request.form()
        title = str(form.get("title") or "").strip()
        description = str(form.get("description") or "").strip()
        phase = str(form.get("phase") or "").strip()
        severity = str(form.get("severity") or "major").strip() or "major"
        visibility = str(form.get("visibility") or "public").strip() or "public"
        markers_json = str(form.get("markers_json") or "[]")

        if len(title) > 200:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="title must be at most 200 characters.",
            )
        if not description:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="description is required.",
            )
        issue_title = title
        issue_description = description
        issue_phase = phase or None
        issue_visibility = visibility
        visibility_provided = "visibility" in form

        audios = [item for item in form.getlist("audios") if isinstance(item, StarletteUploadFile)]
        images = [item for item in form.getlist("images") if isinstance(item, StarletteUploadFile)]
        raw_audio_keys = form.get("audio_object_keys")
        raw_audio_names = form.get("audio_original_filenames")
        audio_object_keys = str(raw_audio_keys) if raw_audio_keys is not None else None
        audio_original_filenames = str(raw_audio_names) if raw_audio_names is not None else None

        parsed_markers = _parse_markers_json(markers_json)

        try:
            severity_enum = IssueSeverity(severity)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"Invalid severity: {severity}")

    if issue_visibility not in {"public", "internal"}:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="visibility must be 'public' or 'internal'.")

    track = db.get(Track, track_id)
    if track is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Track not found.")
    album = ensure_track_visibility(track, current_user, db)
    if not issue_phase:
        # Phase omitted: infer it from the current workflow step so clients
        # don't have to re-derive the step→phase mapping themselves.
        issue_phase = _infer_issue_phase_for_track(track, album)
    effective_phase = _ensure_custom_issue_permission(
        track, album, current_user, issue_phase, db,
    )
    config = parse_workflow_config(album)
    current_step = get_current_step(config, track)
    active_assignment_count = 0
    if current_step and current_step.type == "review" and infer_issue_phase_for_step(current_step) == effective_phase:
        active_assignment_count = db.scalar(
            select(func.count(StageAssignment.id)).where(
                StageAssignment.track_id == track.id,
                StageAssignment.stage_id == current_step.id,
                StageAssignment.status.in_(ASSIGNMENT_ACTIVE_STATUSES),
            )
        ) or 0
    reviewer_scope_count = max(current_step.required_reviewer_count or 1, active_assignment_count) if current_step else 1
    multi_reviewer_context = (
        current_step is not None
        and current_step.type == "review"
        and infer_issue_phase_for_step(current_step) == effective_phase
        and reviewer_scope_count > 1
    )
    if visibility_provided and issue_visibility == "internal" and not multi_reviewer_context:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="visibility='internal' is only allowed during multi-review steps.",
        )
    initial_status = (
        IssueStatus.PENDING_DISCUSSION
        if multi_reviewer_context and (issue_visibility == "internal" or not visibility_provided)
        else IssueStatus.OPEN
    )

    parsed_markers = _validate_and_normalize_markers(parsed_markers)

    # Parse R2 audio keys if provided. Scope them to this issue's track so a
    # user who participates in multiple albums cannot attach audio belonging
    # to another track/album (shared R2 bucket, predictable key layout).
    r2_audio_keys, r2_audio_names = parse_r2_audio_key_list(audio_object_keys, audio_original_filenames)
    if r2_audio_keys:
        verify_r2_audio_keys(r2_audio_keys, expected_prefix=f"tracks/{track_id}")

    # Validate audio files
    total_issue_audio_count = len(audios) + len(r2_audio_keys)
    if total_issue_audio_count > MAX_AUDIOS_PER_ISSUE:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"An issue may contain at most {MAX_AUDIOS_PER_ISSUE} audio files.",
        )
    for audio_file in audios:
        if audio_file.content_type not in ALLOWED_AUDIO_TYPES:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Unsupported audio type: {audio_file.content_type}. Allowed: mp3, wav, flac, aac, ogg.",
            )

    # Validate image files
    if len(images) > MAX_IMAGES_PER_ISSUE:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"An issue may contain at most {MAX_IMAGES_PER_ISSUE} image files.",
        )
    for img_file in images:
        if img_file.content_type not in ALLOWED_IMAGE_TYPES:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Unsupported image type: {img_file.content_type}. Allowed: jpeg, png, gif, webp.",
            )

    source_version_id = None
    _master_delivery_id = None
    if effective_phase in {IssuePhase.PEER, IssuePhase.PRODUCER, IssuePhase.MASTERING}:
        source_version = current_source_version(track)
        if source_version is None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="No source version available.")
        source_version_id = source_version.id
    if effective_phase == IssuePhase.FINAL_REVIEW:
        delivery = current_master_delivery(track)
        if delivery is None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="No master delivery available.")
        _master_delivery_id = delivery.id

    issue = Issue(
        track_id=track_id,
        local_number=next_issue_local_number(db, track_id),
        author_id=current_user.id,
        phase=effective_phase,
        workflow_cycle=track.workflow_cycle,
        source_version_id=source_version_id,
        master_delivery_id=_master_delivery_id,
        title=issue_title,
        description=issue_description,
        severity=severity_enum,
        status=initial_status,
        markers=[
            IssueMarker(
                marker_type=m.marker_type,
                time_start=m.time_start,
                time_end=m.time_end,
            )
            for m in parsed_markers
        ],
    )
    db.add(issue)
    db.flush()  # assign issue.id before logging

    # Handle direct audio uploads
    if audios:
        await save_uploaded_audios(
            db,
            audios,
            subdir="issue_audios",
            row_factory=lambda **kw: IssueAudio(issue_id=issue.id, **kw),
        )

    # Handle R2 audio attachments
    if r2_audio_keys:
        from botocore.exceptions import ClientError
        from app.services.r2 import download_to_temp

        for key, orig_name in zip(r2_audio_keys, r2_audio_names):
            try:
                tmp = download_to_temp(key)
            except ClientError:
                raise HTTPException(status_code=400, detail=f"R2 object not found: {key}")
            try:
                duration = extract_audio_metadata(tmp).duration
            finally:
                tmp.unlink(missing_ok=True)
            db.add(IssueAudio(
                issue_id=issue.id,
                file_path=key,
                storage_backend="r2",
                original_filename=orig_name,
                duration=duration,
            ))

    # Handle image uploads
    if images:
        from app.config import MAX_IMAGE_UPLOAD_SIZE

        issue_images_dir = settings.get_upload_path() / "issue_images"
        issue_images_dir.mkdir(parents=True, exist_ok=True)
        for img_file in images:
            ext = IMAGE_EXT_MAP.get(img_file.content_type or "", ".jpg")
            filename = f"{uuid.uuid4()}{ext}"
            file_path = f"issue_images/{filename}"
            dest = issue_images_dir / filename
            await stream_upload(img_file, dest, MAX_IMAGE_UPLOAD_SIZE)
            db.add(IssueImage(issue_id=issue.id, file_path=file_path))

    summary = issue_summary(issue)
    log_track_event(
        db,
        track,
        current_user,
        "issue_created",
        payload={"phase": effective_phase, "title": summary, "issue_id": issue.id},
    )
    notify_ids = track_composer_actor_ids_for_notify(track, album, db, skip_user_id=current_user.id)
    notify_ids = _visible_issue_notification_user_ids(db, issue, track, notify_ids)
    if notify_ids and not _is_submitter_hidden_issue_status(issue.status):
        notify(db, notify_ids, "new_issue", f"新问题：{summary}",
               f"「{track.title}」上有新的审核问题",
               related_track_id=track.id, related_issue_id=issue.id,
               background_tasks=background_tasks, album_id=track.album_id,
               webhook_context={"actor_id": current_user.id, "actor_name": current_user.display_name})
    mention_context = "issue_internal" if _is_submitter_hidden_issue_status(issue.status) else "issue_public"
    _notify_user_mentions(
        db,
        allowed_user_mention_ids(
            issue_description,
            db,
            track,
            album,
            current_user,
            context=mention_context,
        ),
        title="有人提到了你",
        body=f"「{track.title}」的问题「{summary}」中提到了你",
        track=track,
        issue=issue,
        background_tasks=background_tasks,
    )
    db.commit()
    db.refresh(issue)
    broadcast_track_updated(background_tasks, track.id)
    anonymize_user_ids = _peer_anonymize_user_ids(db, track, current_user)
    return build_issue_read(
        issue,
        db,
        anonymize_user_ids=anonymize_user_ids,
        viewer_user=current_user,
        viewer_track=track,
    )


@router.get("/api/tracks/{track_id}/issues", response_model=list[IssueRead])
def list_issues(
    track_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[IssueRead]:
    track = db.get(Track, track_id)
    if track is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Track not found.")
    ensure_track_visibility(track, current_user, db)

    issues = list(db.scalars(
        select(Issue)
        .where(Issue.track_id == track_id)
        .order_by(Issue.created_at)
        .options(selectinload(Issue.markers), selectinload(Issue.audios), selectinload(Issue.images))
    ).all())
    issues = [issue for issue in issues if issue_visible_to_user(issue, track, current_user)]
    # Pre-fetch all issue authors
    author_ids = {i.author_id for i in issues}
    users_cache = {u.id: u for u in db.scalars(select(User).where(User.id.in_(author_ids))).all()} if author_ids else {}
    anonymize_user_ids = _peer_anonymize_user_ids(db, track, current_user)
    delivery_ids = {issue.master_delivery_id for issue in issues if issue.master_delivery_id is not None}
    master_delivery_metadata = {
        row.id: (row.delivery_number, row.workflow_cycle)
        for row in db.execute(
            select(MasterDelivery.id, MasterDelivery.delivery_number, MasterDelivery.workflow_cycle)
            .where(MasterDelivery.id.in_(delivery_ids))
        )
    } if delivery_ids else {}
    return [
        build_issue_read(
            issue,
            db,
            users_cache=users_cache,
            anonymize_user_ids=anonymize_user_ids,
            viewer_user=current_user,
            viewer_track=track,
            master_delivery_metadata=master_delivery_metadata,
        )
        for issue in issues
    ]


@router.get("/api/issues/{issue_id}", response_model=IssueDetail)
def get_issue(
    issue_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> IssueDetail:
    issue = db.scalar(
        select(Issue)
        .where(Issue.id == issue_id)
        .options(selectinload(Issue.markers), selectinload(Issue.audios), selectinload(Issue.images))
    )
    if issue is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Issue not found.")
    track = db.get(Track, issue.track_id)
    if track is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Track not found.")
    album = ensure_track_visibility(track, current_user, db)
    _ensure_issue_visible_to_user(issue, track, current_user)
    return build_issue_detail_for_user(issue, track, current_user, db)


@router.patch("/api/issues/{issue_id}", response_model=IssueDetail)
async def update_issue(
    issue_id: int,
    background_tasks: BackgroundTasks,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> IssueDetail:
    status_field: Optional[str] = None
    title_provided = False
    title: str = ""
    description: Optional[str] = None
    severity: Optional[str] = None
    status_note: Optional[str] = None
    raw_markers: Optional[list[IssueMarkerCreate]] = None
    images: list[UploadFile] = []
    audios: list[UploadFile] = []

    content_type = (request.headers.get("content-type") or "").lower()
    if content_type.startswith("application/json"):
        try:
            raw_json = await request.json()
            payload = IssueUpdate.model_validate(raw_json)
        except ValidationError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=jsonable_encoder(exc.errors()),
            )
        except Exception:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Invalid request body.",
            )

        status_field = payload.status.value if payload.status is not None else None
        if "title" in payload.model_fields_set:
            title_provided = True
            title = (payload.title or "").strip()
        description = payload.description
        severity = payload.severity.value if payload.severity is not None else None
        status_note = payload.status_note
        raw_markers = payload.markers
    else:
        form = await request.form()
        raw_status = form.get("status")
        raw_title = form.get("title")
        raw_description = form.get("description")
        raw_severity = form.get("severity")
        raw_status_note = form.get("status_note")
        raw_markers_json = form.get("markers_json")

        status_field = str(raw_status).strip() if raw_status is not None else None
        if raw_title is not None:
            title_provided = True
            title = str(raw_title).strip()
            if len(title) > 200:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="title must be at most 200 characters.",
                )
        if raw_description is not None:
            description = str(raw_description)
            if not description.strip():
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="description must not be empty.",
                )
        severity = str(raw_severity).strip() if raw_severity is not None else None
        status_note = str(raw_status_note) if raw_status_note is not None else None
        if raw_markers_json is not None:
            raw_markers = _parse_markers_json(str(raw_markers_json))
        images = [item for item in form.getlist("images") if isinstance(item, StarletteUploadFile)]
        audios = [item for item in form.getlist("audios") if isinstance(item, StarletteUploadFile)]

    issue = db.scalar(
        select(Issue)
        .where(Issue.id == issue_id)
        .options(selectinload(Issue.markers))
    )
    if issue is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Issue not found.")
    track = db.get(Track, issue.track_id)
    if track is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Track not found.")
    album = ensure_track_visibility(track, current_user, db)
    _ensure_issue_visible_to_user(issue, track, current_user)
    _ensure_issue_update_permission(issue, track, album, current_user, db)
    if title_provided or description is not None or bool(severity) or raw_markers is not None:
        _ensure_issue_content_edit_permission(issue, track, album, current_user, db)

    normalized_markers: Optional[list[IssueMarkerCreate]] = (
        _validate_and_normalize_markers(raw_markers) if raw_markers is not None else None
    )

    # Filter out sentinel empty UploadFile entries (no real file selected)
    images = [f for f in images if f.filename]
    audios = [f for f in audios if f.filename]

    # Validate uploaded files
    for img_file in images:
        if img_file.content_type not in ALLOWED_IMAGE_TYPES:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Unsupported image type: {img_file.content_type}.",
            )
    if len(audios) > MAX_AUDIOS_PER_COMMENT:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"A status note may contain at most {MAX_AUDIOS_PER_COMMENT} audio files.",
        )
    for audio_file in audios:
        if audio_file.content_type not in ALLOWED_AUDIO_TYPES:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Unsupported audio type: {audio_file.content_type}.",
            )

    # Parse and validate enum fields
    new_status_enum: Optional[IssueStatus] = None
    if status_field:
        try:
            new_status_enum = IssueStatus(status_field)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"Invalid status: {status_field}")
        _validate_status_transition(issue, new_status_enum, track, album, current_user, db)

    new_severity_enum = None
    if severity:
        try:
            new_severity_enum = IssueSeverity(severity)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"Invalid severity: {severity}")

    old_status = issue.status
    old_title = issue.title
    old_description = issue.description
    old_severity = issue.severity
    old_summary = issue_summary(issue)
    old_markers = _serialize_marker_snapshot(issue.markers)

    update_data: dict = {}
    edit_history_old: dict = {}
    if new_status_enum is not None:
        issue.status = new_status_enum
        update_data["status"] = new_status_enum
    if title_provided:
        if title != old_title:
            edit_history_old["title"] = old_title
        issue.title = title
        update_data["title"] = title
    if description is not None:
        if description != old_description:
            edit_history_old["description"] = old_description
        issue.description = description
        update_data["description"] = description
    if new_severity_enum is not None:
        if new_severity_enum != old_severity:
            edit_history_old["severity"] = old_severity.value
        issue.severity = new_severity_enum
        update_data["severity"] = new_severity_enum
    if normalized_markers is not None:
        new_markers = _serialize_marker_snapshot(normalized_markers)
        if new_markers != old_markers:
            edit_history_old["markers"] = old_markers
            issue.markers.clear()
            db.flush()
            issue.markers.extend(
                IssueMarker(
                    marker_type=m.marker_type,
                    time_start=m.time_start,
                    time_end=m.time_end,
                )
                for m in normalized_markers
            )
        update_data["markers"] = new_markers

    if edit_history_old:
        edit_history_old["summary"] = old_summary
        db.add(EditHistory(
            entity_type="issue",
            entity_id=issue.id,
            old_content=json.dumps(edit_history_old, ensure_ascii=False),
            edited_by_id=current_user.id,
        ))

    new_status = issue.status
    summary = issue_summary(issue)
    effective_note = (status_note or "").strip()
    status_note_comment: Comment | None = None
    if (effective_note or images or audios) and old_status != new_status:
        comment = Comment(
            issue_id=issue.id,
            author_id=current_user.id,
            content=effective_note,
            visibility=_status_note_visibility(old_status, new_status),
            is_status_note=True,
            old_status=old_status.value,
            new_status=new_status.value,
        )
        db.add(comment)
        db.flush()
        status_note_comment = comment

        if images:
            from app.config import MAX_IMAGE_UPLOAD_SIZE
            comment_images_dir = settings.get_upload_path() / "comment_images"
            comment_images_dir.mkdir(parents=True, exist_ok=True)
            for img_file in images:
                ext = IMAGE_EXT_MAP.get(img_file.content_type or "", ".jpg")
                filename = f"{uuid.uuid4()}{ext}"
                file_path = f"comment_images/{filename}"
                dest = comment_images_dir / filename
                await stream_upload(img_file, dest, MAX_IMAGE_UPLOAD_SIZE)
                db.add(CommentImage(comment_id=comment.id, file_path=file_path))

        if audios:
            await save_uploaded_audios(
                db,
                audios,
                subdir="comment_audios",
                row_factory=lambda **kw: CommentAudio(comment_id=comment.id, **kw),
            )

    if old_status != new_status and current_user.id != issue.author_id:
        track = db.get(Track, issue.track_id)
        notify_ids = _visible_issue_notification_user_ids(db, issue, track, [issue.author_id])
        notify(db, notify_ids, "issue_status_changed", "问题状态已更新",
               f"「{summary}」被标记为 {new_status.value}",
               related_track_id=track.id if track else None,
               related_issue_id=issue.id,
               background_tasks=background_tasks, album_id=track.album_id if track else None,
               webhook_context={"actor_id": current_user.id, "actor_name": current_user.display_name})

    if (
        _is_submitter_hidden_issue_status(old_status)
        and not _is_submitter_hidden_issue_status(new_status)
    ):
        notify(
            db,
            _visible_issue_notification_user_ids(
                db, issue, track,
                track_composer_actor_ids_for_notify(track, album, db, skip_user_id=current_user.id),
            ),
            "new_issue",
            f"新问题：{summary}",
            f"「{track.title}」上有新的审核问题",
            related_track_id=track.id,
            related_issue_id=issue.id,
            background_tasks=background_tasks,
            album_id=track.album_id,
            webhook_context={"actor_id": current_user.id, "actor_name": current_user.display_name},
        )

    if status_note_comment is not None:
        note_visibility = status_note_comment.visibility
        _notify_user_mentions(
            db,
            allowed_user_mention_ids(
                status_note_comment.content,
                db,
                track,
                album,
                current_user,
                context=_mention_context_for_visibility(note_visibility),
            ),
            title="有人提到了你",
            body=f"「{track.title}」的问题「{summary}」状态备注中提到了你",
            track=track,
            issue=issue,
            background_tasks=background_tasks,
        )

    log_track_event(
        db,
        track,
        current_user,
        "issue_updated",
        payload={"issue_id": issue.id, **update_data, "title": summary},
    )
    db.commit()
    db.refresh(issue)
    issue_detail = build_issue_detail_for_user(issue, track, current_user, db)
    ws_extra: dict | None = None
    issue_is_public_to_track_subscribers = (
        not _is_submitter_hidden_issue_status(issue.status)
        and not issue_phase_requires_mastering_participant(issue.phase, album)
        and issue.master_delivery_id is None
    )
    if normalized_markers is not None and issue_is_public_to_track_subscribers:
        ws_extra = {
            "issue_id": issue.id,
            "markers": [m.model_dump(mode="json") for m in issue_detail.markers],
        }
    broadcast_track_updated(background_tasks, track.id, extra=ws_extra)
    return issue_detail


@router.post(
    "/api/issues/{issue_id}/comments",
    response_model=CommentRead,
    status_code=status.HTTP_201_CREATED,
)
async def add_comment(
    issue_id: int,
    background_tasks: BackgroundTasks,
    content: Optional[str] = Form(default=None),
    images: list[UploadFile] = File(default=[]),
    audios: list[UploadFile] = File(default=[]),
    audio_object_keys: Optional[str] = Form(default=None),
    audio_original_filenames: Optional[str] = Form(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> CommentRead:
    # Normalise: pydantic v2 + python-multipart may deliver empty fields as None
    effective_content = (content or '').strip()

    # Parse R2 audio keys (newline-separated) if provided
    r2_audio_keys, r2_audio_names = parse_r2_audio_key_list(audio_object_keys, audio_original_filenames)

    issue = db.get(Issue, issue_id)
    if issue is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Issue not found.")
    track = db.get(Track, issue.track_id)
    if track is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Track not found.")
    album = ensure_track_visibility(track, current_user, db)
    _ensure_issue_visible_to_user(issue, track, current_user)

    if not effective_content and not images and not audios and not r2_audio_keys:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="A comment must have text content, at least one image, or at least one audio file.",
        )

    for img_file in images:
        if img_file.content_type not in ALLOWED_IMAGE_TYPES:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Unsupported file type: {img_file.content_type}. Allowed: jpeg, png, gif, webp.",
            )

    total_comment_audio_count = len(audios) + len(r2_audio_keys)
    if total_comment_audio_count > MAX_AUDIOS_PER_COMMENT:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"A comment may contain at most {MAX_AUDIOS_PER_COMMENT} audio files.",
        )
    for audio_file in audios:
        if audio_file.content_type not in ALLOWED_AUDIO_TYPES:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Unsupported audio type: {audio_file.content_type}. Allowed: mp3, wav, flac, aac, ogg.",
            )
    if r2_audio_keys:
        verify_r2_audio_keys(r2_audio_keys, expected_prefix=f"comments/{issue_id}/0")

    comment_visibility = "internal" if _is_submitter_hidden_issue_status(issue.status) else "public"
    comment = Comment(issue_id=issue_id, author_id=current_user.id, content=content or '', visibility=comment_visibility)
    db.add(comment)
    db.flush()

    if images:
        from app.config import MAX_IMAGE_UPLOAD_SIZE

        comment_images_dir = settings.get_upload_path() / "comment_images"
        comment_images_dir.mkdir(parents=True, exist_ok=True)
        for img_file in images:
            ext = IMAGE_EXT_MAP.get(img_file.content_type or "", ".jpg")
            filename = f"{uuid.uuid4()}{ext}"
            file_path = f"comment_images/{filename}"
            dest = comment_images_dir / filename
            await stream_upload(img_file, dest, MAX_IMAGE_UPLOAD_SIZE)
            db.add(CommentImage(comment_id=comment.id, file_path=file_path))

    if audios:
        await save_uploaded_audios(
            db,
            audios,
            subdir="comment_audios",
            row_factory=lambda **kw: CommentAudio(comment_id=comment.id, **kw),
        )

    # R2 audio attachments
    if r2_audio_keys:
        from botocore.exceptions import ClientError
        from app.services.r2 import download_to_temp

        for key, orig_name in zip(r2_audio_keys, r2_audio_names):
            try:
                tmp = download_to_temp(key)
            except ClientError:
                raise HTTPException(status_code=400, detail=f"R2 object not found: {key}")
            try:
                duration = extract_audio_metadata(tmp).duration
            finally:
                tmp.unlink(missing_ok=True)
            db.add(CommentAudio(
                comment_id=comment.id,
                file_path=key,
                storage_backend="r2",
                original_filename=orig_name,
                duration=duration,
            ))

    log_track_event(
        db,
        track,
        current_user,
        "issue_comment_added",
        payload={"issue_id": issue.id},
    )

    participant_ids = [issue.author_id] + [c.author_id for c in issue.comments if c.id != comment.id]
    if comment_visibility == "public":
        participant_ids.extend(track_composer_actor_ids_for_notify(track, album, db, skip_user_id=current_user.id))
    notify_ids = [uid for uid in dict.fromkeys(participant_ids) if uid != current_user.id]
    notify_ids = _visible_issue_notification_user_ids(db, issue, track, notify_ids)
    summary = issue_summary(issue)
    if notify_ids:
        notify(db, notify_ids, "new_comment", "新评论",
               f"「{track.title}」的问题「{summary}」有新评论",
               related_track_id=track.id, related_issue_id=issue.id,
               background_tasks=background_tasks, album_id=track.album_id,
               webhook_context={"actor_id": current_user.id, "actor_name": current_user.display_name})
    _notify_user_mentions(
        db,
        allowed_user_mention_ids(
            comment.content,
            db,
            track,
            album,
            current_user,
            context=_mention_context_for_visibility(comment_visibility),
        ),
        title="有人提到了你",
        body=f"「{track.title}」的问题「{summary}」评论中提到了你",
        track=track,
        issue=issue,
        background_tasks=background_tasks,
    )

    db.commit()
    db.refresh(comment)
    broadcast_track_updated(background_tasks, track.id)
    album = db.get(Album, track.album_id)
    anonymize_user_ids: set[int] = set()
    if album is not None:
        anonymize_user_ids = peer_identity_anonymize_user_ids_for_viewer(db, track, album, current_user)
    return build_comment_read(comment, db, anonymize_user_ids=anonymize_user_ids)


# ── R2 presigned upload for comment audio ────────────────────────────────────

@router.post("/api/issues/{issue_id}/comments/request-audio-upload")
def request_comment_audio_upload(
    issue_id: int,
    params: RequestCommentAudioUploadParams,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> PresignedCommentAudioResponse:
    from app.config import MAX_AUDIO_UPLOAD_SIZE

    if not settings.R2_ENABLED:
        raise HTTPException(status_code=501, detail="R2 storage is not enabled.")

    issue = db.get(Issue, issue_id)
    if issue is None:
        raise HTTPException(status_code=404, detail="Issue not found.")
    track = db.get(Track, issue.track_id)
    if track is None:
        raise HTTPException(status_code=404, detail="Track not found.")
    ensure_track_visibility(track, current_user, db)
    _ensure_issue_visible_to_user(issue, track, current_user)

    if len(params.files) > MAX_AUDIOS_PER_COMMENT:
        raise HTTPException(status_code=422, detail=f"A comment may contain at most {MAX_AUDIOS_PER_COMMENT} audio files.")

    from app.services.r2 import generate_upload_url, make_object_key

    uploads = []
    for f in params.files:
        ext = Path(f.filename).suffix.lower()
        if ext not in ALLOWED_AUDIO_EXTENSIONS:
            raise HTTPException(status_code=422, detail=f"Unsupported audio format: {ext}")
        if f.file_size <= 0:
            raise HTTPException(status_code=422, detail="File size must be positive.")
        if f.file_size > MAX_AUDIO_UPLOAD_SIZE:
            raise HTTPException(status_code=413, detail=f"File too large. Maximum size is {MAX_AUDIO_UPLOAD_SIZE // (1024 * 1024)} MB.")

        object_key = make_object_key(f"comments/{issue_id}", 0, f.filename)
        upload_url = generate_upload_url(object_key, f.content_type, content_length=f.file_size)
        uploads.append(PresignedUploadResponse(
            upload_url=upload_url,
            object_key=object_key,
            upload_id=uuid.uuid4().hex,
            expires_in=settings.R2_PRESIGNED_UPLOAD_EXPIRY,
        ))

    return PresignedCommentAudioResponse(uploads=uploads)


@router.patch("/api/tracks/{track_id}/issues/batch", response_model=list[IssueRead])
def batch_update_issues(
    track_id: int,
    payload: IssueBatchUpdate,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[IssueRead]:
    track = db.get(Track, track_id)
    if track is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Track not found.")
    album = _album_for_track(track, db)
    ensure_track_visibility(track, current_user, db)

    issues = list(db.scalars(
        select(Issue).where(Issue.id.in_(payload.issue_ids), Issue.track_id == track_id)
    ).all())

    status_note_comments: list[tuple[Issue, Comment]] = []
    for issue in issues:
        _ensure_issue_visible_to_user(issue, track, current_user)
        _ensure_issue_update_permission(issue, track, album, current_user, db)
        _validate_status_transition(issue, payload.status, track, album, current_user, db)
        old_status = issue.status
        issue.status = payload.status
        if payload.status_note and old_status != payload.status:
            comment = Comment(
                issue_id=issue.id,
                author_id=current_user.id,
                content=payload.status_note,
                visibility=_status_note_visibility(old_status, payload.status),
                is_status_note=True,
                old_status=old_status.value,
                new_status=payload.status.value,
            )
            db.add(comment)
            db.flush()
            status_note_comments.append((issue, comment))

    for issue, comment in status_note_comments:
        _notify_user_mentions(
            db,
            allowed_user_mention_ids(
                comment.content,
                db,
                track,
                album,
                current_user,
                context=_mention_context_for_visibility(comment.visibility),
            ),
            title="有人提到了你",
            body=f"「{track.title}」的问题「{issue_summary(issue)}」状态备注中提到了你",
            track=track,
            issue=issue,
            background_tasks=background_tasks,
        )

    db.commit()
    broadcast_track_updated(background_tasks, track.id)
    for issue in issues:
        db.refresh(issue)
    anonymize_user_ids = _peer_anonymize_user_ids(db, track, current_user)
    delivery_ids = {issue.master_delivery_id for issue in issues if issue.master_delivery_id is not None}
    master_delivery_metadata = {
        row.id: (row.delivery_number, row.workflow_cycle)
        for row in db.execute(
            select(MasterDelivery.id, MasterDelivery.delivery_number, MasterDelivery.workflow_cycle)
            .where(MasterDelivery.id.in_(delivery_ids))
        )
    } if delivery_ids else {}
    return [
        build_issue_read(
            issue,
            db,
            anonymize_user_ids=anonymize_user_ids,
            viewer_user=current_user,
            viewer_track=track,
            master_delivery_metadata=master_delivery_metadata,
        )
        for issue in issues
    ]


# ── issue audio file serving ─────────────────────────────────────────────────


@router.get("/api/issue-audios/{audio_id}/file")
def serve_issue_audio(
    audio_id: int,
    resolve: str | None = Query(default=None),
    db: Session = Depends(get_db),
    bearer_user: User | None = Depends(get_current_user_optional),
    token_user: User | None = Depends(get_user_from_token_param),
):
    user = bearer_user or token_user
    if user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required.")

    audio = db.get(IssueAudio, audio_id)
    if audio is None:
        raise HTTPException(status_code=404, detail="Issue audio not found.")

    issue = db.get(Issue, audio.issue_id)
    track = db.get(Track, issue.track_id) if issue else None
    if not track:
        raise HTTPException(status_code=404, detail="Associated track not found.")
    ensure_track_visibility(track, user, db)
    _ensure_issue_visible_to_user(issue, track, user)

    if audio.storage_backend == "r2":
        from app.services.r2 import generate_download_url

        url = generate_download_url(audio.file_path)
        headers = {"Cache-Control": "private, no-store"}
        if resolve == "json":
            return JSONResponse({"url": url}, headers=headers)
        return RedirectResponse(url, status_code=302, headers=headers)

    if resolve == "json":
        return JSONResponse({"url": None}, headers={"Cache-Control": "private, no-store"})

    file_path = settings.get_upload_path() / audio.file_path
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Audio file missing from disk.")
    media_type = AUDIO_MIME_MAP.get(file_path.suffix.lower(), "audio/octet-stream")
    return FileResponse(
        path=str(file_path),
        media_type=media_type,
        filename=audio.original_filename,
        headers={"Cache-Control": "private, no-store"},
    )


# ── comment audio file serving ───────────────────────────────────────────────


@router.get("/api/comment-audios/{audio_id}/file")
def serve_comment_audio(
    audio_id: int,
    resolve: str | None = Query(default=None),
    db: Session = Depends(get_db),
    bearer_user: User | None = Depends(get_current_user_optional),
    token_user: User | None = Depends(get_user_from_token_param),
):
    user = bearer_user or token_user
    if user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required.")

    audio = db.get(CommentAudio, audio_id)
    if audio is None:
        raise HTTPException(status_code=404, detail="Comment audio not found.")

    comment = db.get(Comment, audio.comment_id)
    issue = db.get(Issue, comment.issue_id) if comment else None
    track = db.get(Track, issue.track_id) if issue else None
    if not track:
        raise HTTPException(status_code=404, detail="Associated track not found.")
    ensure_track_visibility(track, user, db)
    _ensure_issue_visible_to_user(issue, track, user)
    _ensure_comment_visible_to_user(comment, track, user, db)

    if audio.storage_backend == "r2":
        from app.services.r2 import generate_download_url

        url = generate_download_url(audio.file_path)
        headers = {"Cache-Control": "private, no-store"}
        if resolve == "json":
            return JSONResponse({"url": url}, headers=headers)
        return RedirectResponse(url, status_code=302, headers=headers)

    if resolve == "json":
        return JSONResponse({"url": None}, headers={"Cache-Control": "private, no-store"})

    # Local file
    file_path = settings.get_upload_path() / audio.file_path
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Audio file missing from disk.")
    media_type = AUDIO_MIME_MAP.get(file_path.suffix.lower(), "audio/octet-stream")
    return FileResponse(
        path=str(file_path),
        media_type=media_type,
        filename=audio.original_filename,
        headers={"Cache-Control": "private, no-store"},
    )


# ── comment edit / delete ──────────────────────────────────────────────────


@router.patch("/api/comments/{comment_id}", response_model=CommentRead)
def update_comment(
    comment_id: int,
    payload: CommentUpdate,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> CommentRead:
    comment = db.get(Comment, comment_id)
    if comment is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Comment not found.")
    issue = db.get(Issue, comment.issue_id)
    track = db.get(Track, issue.track_id) if issue else None
    if track is not None:
        ensure_track_visibility(track, current_user, db)
        _ensure_issue_visible_to_user(issue, track, current_user)
        _ensure_comment_visible_to_user(comment, track, current_user, db)
    if comment.author_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the author can edit this comment.")
    if comment.is_status_note:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Status notes cannot be edited.")

    if comment.content != payload.content:
        db.add(EditHistory(
            entity_type="comment",
            entity_id=comment.id,
            old_content=comment.content,
            edited_by_id=current_user.id,
        ))
        comment.content = payload.content
        comment.edited_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(comment)
    issue = db.get(Issue, comment.issue_id)
    if issue is not None:
        broadcast_track_updated(background_tasks, issue.track_id)
    anonymize_user_ids: set[int] = set()
    if track is not None:
        anonymize_user_ids = _peer_anonymize_user_ids(db, track, current_user)
    return build_comment_read(comment, db, anonymize_user_ids=anonymize_user_ids)


@router.delete("/api/comments/{comment_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_comment(
    comment_id: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> None:
    comment = db.get(Comment, comment_id)
    if comment is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Comment not found.")
    issue = db.get(Issue, comment.issue_id)
    track = db.get(Track, issue.track_id) if issue else None
    if track is not None:
        ensure_track_visibility(track, current_user, db)
        _ensure_issue_visible_to_user(issue, track, current_user)
        _ensure_comment_visible_to_user(comment, track, current_user, db)
    if comment.author_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the author can delete this comment.")
    if comment.is_status_note:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Status notes cannot be deleted.")

    issue_id = comment.issue_id
    db.delete(comment)
    db.commit()
    issue = db.get(Issue, issue_id)
    if issue is not None:
        broadcast_track_updated(background_tasks, issue.track_id)


@router.get("/api/comments/{comment_id}/history", response_model=list[EditHistoryRead])
def get_comment_history(
    comment_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[EditHistoryRead]:
    comment = db.get(Comment, comment_id)
    if comment is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Comment not found.")
    issue = db.get(Issue, comment.issue_id)
    if issue:
        track = db.get(Track, issue.track_id)
        if track:
            ensure_track_visibility(track, current_user, db)
            _ensure_issue_visible_to_user(issue, track, current_user)
            _ensure_comment_visible_to_user(comment, track, current_user, db)

    histories = list(db.scalars(
        select(EditHistory)
        .where(EditHistory.entity_type == "comment", EditHistory.entity_id == comment_id)
        .order_by(EditHistory.created_at.desc())
    ).all())
    return [EditHistoryRead.model_validate(h) for h in histories]


def _attachment_image_response(file_path: str) -> FileResponse:
    upload_root = settings.get_upload_path().resolve()
    path = (upload_root / file_path).resolve()
    if (
        not path.is_relative_to(upload_root)
        or path.suffix.lower() not in ALLOWED_IMAGE_EXTENSIONS
        or not path.is_file()
    ):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Image not found.")
    return FileResponse(path, headers={"Cache-Control": "private, no-store"})


@router.get("/api/issue-images/{image_id}/file")
def get_issue_image(
    image_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> FileResponse:
    image = db.get(IssueImage, image_id)
    if image is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Image not found.")
    issue = db.get(Issue, image.issue_id)
    track = db.get(Track, issue.track_id) if issue else None
    if track is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Image not found.")
    ensure_track_visibility(track, current_user, db)
    _ensure_issue_visible_to_user(issue, track, current_user)
    return _attachment_image_response(image.file_path)


@router.get("/api/comment-images/{image_id}/file")
def get_comment_image(
    image_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> FileResponse:
    image = db.get(CommentImage, image_id)
    if image is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Image not found.")
    comment = db.get(Comment, image.comment_id)
    issue = db.get(Issue, comment.issue_id) if comment else None
    track = db.get(Track, issue.track_id) if issue else None
    if track is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Image not found.")
    ensure_track_visibility(track, current_user, db)
    _ensure_issue_visible_to_user(issue, track, current_user)
    _ensure_comment_visible_to_user(comment, track, current_user, db)
    return _attachment_image_response(image.file_path)
