"""Read-only track share links for external composers and collaborators.

Managers can mint time-limited, revocable read-only share links for a track.
Public guests opening a valid link can listen to the track's source audio
(and current-cycle confirmed master audio in ``final_review`` / ``completed``
when permitted) and read public timecoded feedback without logging in.

Privacy invariants enforced on every public response:
* Internal issues (``pending_discussion``, ``internal_resolved``) are excluded.
* Internal comments (``visibility != "public"``) are excluded.
* Peer-review authors (non-manager) are anonymized with ``fnv1a_anon_token``.
* Mastering notes, track discussions, user IDs, emails, and usernames are omitted.
"""

from datetime import datetime, timedelta, timezone
import secrets

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.anon import fnv1a_anon_token
from app.circle_permissions import album_manager_user_ids, require_album_manager
from app.config import settings
from app.database import get_db
from app.models.album import Album
from app.models.comment import Comment
from app.models.comment_image import CommentImage
from app.models.issue import Issue, IssuePhase, IssueStatus
from app.models.issue_image import IssueImage
from app.models.master_delivery import MasterDelivery
from app.models.stage_assignment import StageAssignment
from app.models.track import Track, TrackStatus
from app.models.track_share_link import TrackShareLink
from app.models.user import User
from app.routers.tracks import _serve_audio
from app.schemas.issue import IssueMarkerRead
from app.schemas.share import (
    SharedCommentRead,
    SharedIssueRead,
    SharedTrackView,
    TrackShareLinkCreate,
    TrackShareLinkRead,
)
from app.security import get_current_user
from app.services.attachments import ALLOWED_IMAGE_EXTENSIONS
from app.workflow_engine import get_current_step, infer_issue_phase_for_step, parse_workflow_config

router = APIRouter(tags=["shares"])


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _is_link_active(link: TrackShareLink, now: datetime | None = None) -> bool:
    if link.revoked_at is not None:
        return False
    expires_at = _as_utc(link.expires_at)
    if expires_at is not None:
        current = now or datetime.now(timezone.utc)
        if expires_at <= current:
            return False
    return True


def _link_to_read(link: TrackShareLink) -> TrackShareLinkRead:
    return TrackShareLinkRead(
        id=link.id,
        track_id=link.track_id,
        token=link.token,
        allow_master=link.allow_master,
        expires_at=link.expires_at,
        revoked_at=link.revoked_at,
        access_count=link.access_count or 0,
        last_accessed_at=link.last_accessed_at,
        created_at=link.created_at,
        is_active=_is_link_active(link),
    )


def _resolve_active_share_link(
    token: str,
    db: Session,
) -> tuple[TrackShareLink, Track, Album]:
    link = db.scalars(
        select(TrackShareLink).where(TrackShareLink.token == token)
    ).first()
    if link is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Share link not found.",
        )
    if link.revoked_at is not None:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="This share link has been revoked.",
        )
    expires_at = _as_utc(link.expires_at)
    if expires_at is not None and expires_at <= datetime.now(timezone.utc):
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="This share link has expired.",
        )

    track = db.scalars(
        select(Track)
        .options(
            selectinload(Track.source_versions),
            selectinload(Track.master_deliveries),
        )
        .where(Track.id == link.track_id)
    ).first()
    if track is None or track.archived_at is not None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Track is no longer available.",
        )
    album = db.get(Album, track.album_id)
    if album is None or album.archived_at is not None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Album is no longer available.",
        )
    return link, track, album


def _playable_source(track: Track) -> tuple[str | None, str]:
    if track.file_path:
        return track.file_path, track.storage_backend or "local"
    for sv in reversed(track.source_versions):
        if sv.source_kind == "file" and sv.file_path:
            return sv.file_path, sv.storage_backend or "local"
    return None, "local"


def _shareable_master_delivery(link: TrackShareLink, track: Track) -> MasterDelivery | None:
    if not link.allow_master:
        return None
    if track.status not in {TrackStatus.FINAL_REVIEW.value, TrackStatus.COMPLETED.value}:
        return None
    candidates = [
        d
        for d in track.master_deliveries
        if d.workflow_cycle == track.workflow_cycle
        and d.delivery_kind == "file"
        and d.file_path
        and d.confirmed_at is not None
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda d: (d.delivery_number, d.id))


def _stage_label_for_track(track: Track, album: Album) -> str:
    if track.status == TrackStatus.COMPLETED.value:
        return "Completed"
    if track.status == TrackStatus.REJECTED.value:
        return "Rejected"
    try:
        config = parse_workflow_config(album)
        step = get_current_step(config, track)
        if step is not None:
            return step.label
    except Exception:
        pass
    return track.status


def _peer_reviewer_ids_for_track(db: Session, track: Track, album: Album) -> set[int]:
    ids: set[int] = set()
    if track.peer_reviewer_id is not None:
        ids.add(track.peer_reviewer_id)
    stage_ids: list[str] = []
    try:
        config = parse_workflow_config(album)
        for step in config.get("steps", []):
            if step.get("type") == "review" and step.get("assignee_role") == "peer_reviewer":
                stage_ids.append(step["id"])
    except Exception:
        stage_ids = []
    if not stage_ids:
        stage_ids = ["peer_review"]
    assigned = db.scalars(
        select(StageAssignment.user_id).where(
            StageAssignment.track_id == track.id,
            StageAssignment.stage_id.in_(stage_ids),
        )
    ).all()
    ids.update(uid for uid in assigned if uid is not None)
    return ids


_SHARE_HIDDEN_ISSUE_STATUSES = {
    IssueStatus.PENDING_DISCUSSION.value,
    IssueStatus.INTERNAL_RESOLVED.value,
}


def _is_issue_share_visible(issue: Issue | None, track_id: int) -> bool:
    if issue is None or issue.track_id != track_id:
        return False
    status_value = issue.status.value if isinstance(issue.status, IssueStatus) else str(issue.status)
    return status_value not in _SHARE_HIDDEN_ISSUE_STATUSES


def _share_image_response(file_path: str) -> FileResponse:
    upload_root = settings.get_upload_path().resolve()
    try:
        path = (upload_root / file_path).resolve()
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Image not found.")
    if (
        not path.is_relative_to(upload_root)
        or path.suffix.lower() not in ALLOWED_IMAGE_EXTENSIONS
        or not path.is_file()
    ):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Image not found.")
    return FileResponse(
        path,
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


def _format_shared_author(
    author_id: int,
    users_by_id: dict[int, User],
    *,
    is_peer_phase: bool,
    peer_reviewer_ids: set[int],
    manager_ids: set[int],
) -> tuple[str, bool]:
    should_mask = (is_peer_phase and author_id not in manager_ids) or (
        author_id in peer_reviewer_ids and author_id not in manager_ids
    )
    if should_mask:
        return f"#{fnv1a_anon_token(author_id)}", True
    user = users_by_id.get(author_id)
    if user is None:
        return f"#{fnv1a_anon_token(author_id)}", True
    return user.display_name, False


# ── Manager endpoints (authenticated) ─────────────────────────────────────────


@router.get("/api/tracks/{track_id}/share-links", response_model=list[TrackShareLinkRead])
def list_track_share_links(
    track_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[TrackShareLinkRead]:
    track = db.get(Track, track_id)
    if track is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Track not found.")
    album = db.get(Album, track.album_id)
    if album is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Album not found.")
    require_album_manager(album, current_user, db)

    links = db.scalars(
        select(TrackShareLink)
        .where(TrackShareLink.track_id == track.id)
        .order_by(TrackShareLink.created_at.desc(), TrackShareLink.id.desc())
    ).all()
    return [_link_to_read(link) for link in links]


@router.post(
    "/api/tracks/{track_id}/share-links",
    response_model=TrackShareLinkRead,
    status_code=status.HTTP_201_CREATED,
)
def create_track_share_link(
    track_id: int,
    payload: TrackShareLinkCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> TrackShareLinkRead:
    track = db.get(Track, track_id)
    if track is None or track.archived_at is not None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Track not found.")
    album = db.get(Album, track.album_id)
    if album is None or album.archived_at is not None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Album not found.")
    require_album_manager(album, current_user, db)

    now = datetime.now(timezone.utc)
    expires_at = (
        now + timedelta(days=payload.expires_in_days)
        if payload.expires_in_days is not None
        else None
    )
    link = TrackShareLink(
        track_id=track.id,
        token=secrets.token_urlsafe(24),
        created_by_id=current_user.id,
        allow_master=payload.allow_master,
        expires_at=expires_at,
    )
    db.add(link)
    db.commit()
    db.refresh(link)
    return _link_to_read(link)


@router.delete(
    "/api/tracks/{track_id}/share-links/{link_id}",
    response_model=TrackShareLinkRead,
)
def revoke_track_share_link(
    track_id: int,
    link_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> TrackShareLinkRead:
    track = db.get(Track, track_id)
    if track is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Track not found.")
    album = db.get(Album, track.album_id)
    if album is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Album not found.")
    require_album_manager(album, current_user, db)

    link = db.scalars(
        select(TrackShareLink).where(
            TrackShareLink.id == link_id,
            TrackShareLink.track_id == track.id,
        )
    ).first()
    if link is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Share link not found.")
    if link.revoked_at is None:
        link.revoked_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(link)
    return _link_to_read(link)


# ── Public read-only endpoints (no authentication required) ───────────────────


@router.get("/api/share/{token}", response_model=SharedTrackView)
def get_shared_track(
    token: str,
    db: Session = Depends(get_db),
) -> SharedTrackView:
    link, track, album = _resolve_active_share_link(token, db)
    link.access_count = (link.access_count or 0) + 1
    link.last_accessed_at = datetime.now(timezone.utc)
    db.commit()

    source_path, _ = _playable_source(track)
    master_delivery = _shareable_master_delivery(link, track)

    # Load public issues and their public comments
    issues = db.scalars(
        select(Issue)
        .options(
            selectinload(Issue.markers),
            selectinload(Issue.images),
            selectinload(Issue.comments).selectinload(Comment.images),
        )
        .where(
            Issue.track_id == track.id,
            Issue.status.notin_([IssueStatus.PENDING_DISCUSSION, IssueStatus.INTERNAL_RESOLVED]),
        )
        .order_by(Issue.local_number.asc(), Issue.id.asc())
    ).all()

    author_ids: set[int] = set()
    for issue in issues:
        author_ids.add(issue.author_id)
        for comment in issue.comments:
            if comment.visibility == "public":
                author_ids.add(comment.author_id)

    users_by_id: dict[int, User] = {}
    if author_ids:
        for u in db.scalars(select(User).where(User.id.in_(author_ids))).all():
            users_by_id[u.id] = u

    manager_ids = album_manager_user_ids(db, album)
    peer_reviewer_ids = _peer_reviewer_ids_for_track(db, track, album)

    source_version_num_by_id = {sv.id: sv.version_number for sv in track.source_versions}
    master_delivery_num_by_id = {md.id: md.delivery_number for md in track.master_deliveries}

    peer_step_ids: set[str] = {IssuePhase.PEER.value, "peer_review", "peer_revision"}
    try:
        config = parse_workflow_config(album)
        from app.workflow_engine import get_steps

        for step in get_steps(config):
            if infer_issue_phase_for_step(step) == IssuePhase.PEER.value:
                peer_step_ids.add(step.id)
    except Exception:
        pass

    shared_issues: list[SharedIssueRead] = []
    for issue in issues:
        is_peer_phase = issue.phase in peer_step_ids
        author_name, is_anon = _format_shared_author(
            issue.author_id,
            users_by_id,
            is_peer_phase=is_peer_phase,
            peer_reviewer_ids=peer_reviewer_ids,
            manager_ids=manager_ids,
        )
        public_comments = sorted(
            [c for c in issue.comments if c.visibility == "public"],
            key=lambda c: (c.created_at, c.id),
        )
        shared_comments: list[SharedCommentRead] = []
        for comment in public_comments:
            c_name, c_anon = _format_shared_author(
                comment.author_id,
                users_by_id,
                is_peer_phase=is_peer_phase,
                peer_reviewer_ids=peer_reviewer_ids,
                manager_ids=manager_ids,
            )
            shared_comments.append(
                SharedCommentRead(
                    id=comment.id,
                    author_name=c_name,
                    is_anonymous=c_anon,
                    content=comment.content,
                    is_status_note=comment.is_status_note,
                    old_status=comment.old_status,
                    new_status=comment.new_status,
                    images=[
                        f"/api/share/{token}/comment-images/{img.id}"
                        for img in sorted(comment.images, key=lambda item: item.id)
                    ],
                    created_at=comment.created_at,
                )
            )
        shared_issues.append(
            SharedIssueRead(
                id=issue.id,
                local_number=issue.local_number,
                phase=issue.phase,
                severity=issue.severity,
                status=issue.status,
                title=issue.title,
                description=issue.description,
                author_name=author_name,
                is_anonymous=is_anon,
                source_version_number=source_version_num_by_id.get(issue.source_version_id)
                if issue.source_version_id
                else None,
                master_delivery_number=master_delivery_num_by_id.get(issue.master_delivery_id)
                if issue.master_delivery_id
                else None,
                markers=[IssueMarkerRead.model_validate(m) for m in issue.markers],
                images=[
                    f"/api/share/{token}/issue-images/{img.id}"
                    for img in sorted(issue.images, key=lambda item: item.id)
                ],
                comments=shared_comments,
                created_at=issue.created_at,
            )
        )

    return SharedTrackView(
        track_id=track.id,
        title=track.title,
        artist=track.artist,
        album_title=album.title,
        album_cover_image=album.cover_image,
        album_cover_color=album.cover_color,
        track_number=track.track_number,
        bpm=track.bpm,
        original_title=track.original_title,
        original_artist=track.original_artist,
        status=track.status,
        stage_label=_stage_label_for_track(track, album),
        version=track.version,
        duration=track.duration,
        author_notes=track.author_notes,
        has_source_audio=bool(source_path),
        source_audio_url=f"/api/share/{token}/source-audio" if source_path else None,
        has_master_audio=master_delivery is not None,
        master_audio_url=f"/api/share/{token}/master-audio" if master_delivery is not None else None,
        master_delivery_number=master_delivery.delivery_number if master_delivery is not None else None,
        master_delivery_message=master_delivery.delivery_message if master_delivery is not None else None,
        expires_at=link.expires_at,
        issues=shared_issues,
    )


@router.get("/api/share/{token}/source-audio")
def get_shared_source_audio(
    token: str,
    resolve: str | None = Query(default=None),
    db: Session = Depends(get_db),
):
    _, track, _ = _resolve_active_share_link(token, db)
    file_path, storage_backend = _playable_source(track)
    if not file_path:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Source audio file is not available.",
        )
    return _serve_audio(
        file_path,
        storage_backend,
        f"track_{track.id}_v{track.version}",
        resolve=resolve,
    )


@router.get("/api/share/{token}/master-audio")
def get_shared_master_audio(
    token: str,
    resolve: str | None = Query(default=None),
    db: Session = Depends(get_db),
):
    link, track, _ = _resolve_active_share_link(token, db)
    delivery = _shareable_master_delivery(link, track)
    if delivery is None or not delivery.file_path:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Master audio file is not available for this share link.",
        )
    return _serve_audio(
        delivery.file_path,
        delivery.storage_backend or "local",
        f"track_{track.id}_master_v{delivery.delivery_number}",
        resolve=resolve,
    )


@router.get("/api/share/{token}/issue-images/{image_id}")
def get_shared_issue_image(
    token: str,
    image_id: int,
    db: Session = Depends(get_db),
) -> FileResponse:
    _, track, _ = _resolve_active_share_link(token, db)
    image = db.get(IssueImage, image_id)
    if image is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Image not found.")
    issue = db.get(Issue, image.issue_id)
    if not _is_issue_share_visible(issue, track.id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Image not found.")
    return _share_image_response(image.file_path)


@router.get("/api/share/{token}/comment-images/{image_id}")
def get_shared_comment_image(
    token: str,
    image_id: int,
    db: Session = Depends(get_db),
) -> FileResponse:
    _, track, _ = _resolve_active_share_link(token, db)
    image = db.get(CommentImage, image_id)
    if image is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Image not found.")
    comment = db.get(Comment, image.comment_id)
    if comment is None or comment.visibility != "public":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Image not found.")
    issue = db.get(Issue, comment.issue_id)
    if not _is_issue_share_visible(issue, track.id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Image not found.")
    return _share_image_response(image.file_path)
