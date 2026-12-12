from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.models.album import Album
from app.models.album_member import AlbumMember
from app.models.circle import Circle
from app.models.invitation import Invitation, InvitationStatus
from app.models.stage_assignment import StageAssignment, StageAssignmentStatus
from app.models.track import Track
from app.models.user import User
from app.services.track_queries import engaged_assignment_status_clause
from app.workflow_engine import try_settle_review_step

ASSIGNMENT_CANCEL_REASON_CIRCLE_MEMBERSHIP_REVOKED = "circle_membership_revoked"


def revoke_circle_member_resource_access(db: Session, circle_id: int, user_id: int) -> None:
    """Remove access derived from membership in a circle without committing."""
    album_ids = select(Album.id).where(Album.circle_id == circle_id)
    track_ids = select(Track.id).where(Track.album_id.in_(album_ids))
    affected_track_ids = list(
        db.scalars(
            select(StageAssignment.track_id)
            .distinct()
            .where(
                StageAssignment.track_id.in_(track_ids),
                StageAssignment.user_id == user_id,
                engaged_assignment_status_clause(),
            )
        ).all()
    )

    db.execute(
        delete(AlbumMember).where(
            AlbumMember.album_id.in_(album_ids),
            AlbumMember.user_id == user_id,
        )
    )
    db.execute(
        update(Album)
        .where(
            Album.circle_id == circle_id,
            Album.mastering_engineer_id == user_id,
        )
        .values(mastering_engineer_id=None)
    )
    db.execute(
        update(Track)
        .where(
            Track.album_id.in_(album_ids),
            Track.peer_reviewer_id == user_id,
        )
        .values(peer_reviewer_id=None)
    )
    db.execute(
        update(StageAssignment)
        .where(
            StageAssignment.track_id.in_(track_ids),
            StageAssignment.user_id == user_id,
            engaged_assignment_status_clause(),
        )
        .values(
            status=StageAssignmentStatus.CANCELLED.value,
            cancellation_reason=ASSIGNMENT_CANCEL_REASON_CIRCLE_MEMBERSHIP_REVOKED,
        )
    )
    db.execute(
        delete(Invitation).where(
            Invitation.album_id.in_(album_ids),
            Invitation.user_id == user_id,
            Invitation.status == InvitationStatus.PENDING.value,
        )
    )

    if not affected_track_ids:
        return

    db.flush()
    circle = db.get(Circle, circle_id)
    circle_owner = db.get(User, circle.created_by) if circle and circle.created_by else None
    candidate_tracks = list(
        db.scalars(
            select(Track)
            .join(Album, Track.album_id == Album.id)
            .where(
                Track.id.in_(affected_track_ids),
                Track.archived_at.is_(None),
                Album.archived_at.is_(None),
                Track.status.notin_(["completed", "rejected"]),
            )
            .order_by(Track.id.asc())
            .execution_options(populate_existing=True)
        ).all()
    )
    albums_by_id: dict[int, Album] = {}
    producers_by_id: dict[int, User | None] = {}
    for track in candidate_tracks:
        album = albums_by_id.get(track.album_id)
        if album is None:
            album = db.get(Album, track.album_id)
            if album is None:
                continue
            albums_by_id[track.album_id] = album
        actor: User | None = None
        if album.producer_id is not None:
            if album.producer_id not in producers_by_id:
                producers_by_id[album.producer_id] = db.get(User, album.producer_id)
            actor = producers_by_id[album.producer_id]
        if actor is None:
            actor = circle_owner
        try_settle_review_step(
            db,
            album,
            track,
            actor=actor,
            background_tasks=None,
            exclude_user_ids={user_id},
        )
