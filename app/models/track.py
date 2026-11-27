import enum
from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, Enum, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

ARCHIVE_RETENTION_DAYS = 14


class TrackStatus(str, enum.Enum):
    """Terminal / special track statuses used by the runtime.

    Active workflow step IDs (e.g. ``"intake"``, ``"peer_review"``,
    ``"mastering"``) are plain strings stored in ``track.status`` and
    are NOT part of this enum — they are defined in the album's
    ``workflow_config``.
    """

    FINAL_REVIEW = "final_review"
    SOURCE_FOLLOWUP_PENDING = "source_followup_pending"
    COMPLETED = "completed"
    REJECTED = "rejected"


class RejectionMode(str, enum.Enum):
    FINAL = "final"
    RESUBMITTABLE = "resubmittable"


class WorkflowVariant(str, enum.Enum):
    STANDARD = "standard"
    PRODUCER_DIRECT = "producer_direct"


class Track(Base):
    __tablename__ = "tracks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    artist: Mapped[str] = mapped_column(String(100), nullable=False)
    album_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("albums.id"), nullable=False, index=True
    )
    submitter_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=True, index=True
    )
    proxy_uploader_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=True, index=True
    )
    peer_reviewer_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=True, index=True
    )
    file_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    storage_backend: Mapped[str] = mapped_column(String(10), nullable=False, default="local")
    duration: Mapped[float | None] = mapped_column(Float, nullable=True)
    bpm: Mapped[str | None] = mapped_column(String(100), nullable=True)
    original_title: Mapped[str | None] = mapped_column(String(200), nullable=True)
    original_artist: Mapped[str | None] = mapped_column(String(200), nullable=True)
    external_submitter_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    track_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        default="intake",
    )
    rejection_mode: Mapped[RejectionMode | None] = mapped_column(
        Enum(RejectionMode, values_callable=lambda items: [item.value for item in items]),
        nullable=True,
    )
    workflow_variant: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=WorkflowVariant.STANDARD.value,
        server_default=WorkflowVariant.STANDARD.value,
    )
    flexible_review_stages: Mapped[str | None] = mapped_column(Text, nullable=True)
    review_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    workflow_cycle: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None, index=True)
    is_public: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    author_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    mastering_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    audio_spec_overrides: Mapped[str | None] = mapped_column(Text, nullable=True)
    premaster_spec_override: Mapped[str | None] = mapped_column(Text, nullable=True)
    requested_revision_type: Mapped[str | None] = mapped_column(String(20), nullable=True, default=None)

    composer_links: Mapped[list["TrackComposer"]] = relationship(  # noqa: F821
        "TrackComposer",
        back_populates="track",
        cascade="all, delete-orphan",
    )
    external_composer_links: Mapped[list["TrackExternalComposer"]] = relationship(  # noqa: F821
        "TrackExternalComposer",
        back_populates="track",
        cascade="all, delete-orphan",
        order_by="TrackExternalComposer.sort_order",
    )
    album: Mapped["Album"] = relationship("Album", back_populates="tracks")  # noqa: F821
    submitter: Mapped["User | None"] = relationship(  # noqa: F821
        "User", foreign_keys=[submitter_id]
    )
    proxy_uploader: Mapped["User | None"] = relationship(  # noqa: F821
        "User", foreign_keys=[proxy_uploader_id]
    )
    peer_reviewer: Mapped["User | None"] = relationship(  # noqa: F821
        "User", foreign_keys=[peer_reviewer_id]
    )
    issues: Mapped[list["Issue"]] = relationship(  # noqa: F821
        "Issue", back_populates="track", cascade="all, delete-orphan"
    )
    source_versions: Mapped[list["TrackSourceVersion"]] = relationship(  # noqa: F821
        "TrackSourceVersion",
        back_populates="track",
        cascade="all, delete-orphan",
        order_by="TrackSourceVersion.version_number",
    )
    master_deliveries: Mapped[list["MasterDelivery"]] = relationship(  # noqa: F821
        "MasterDelivery",
        back_populates="track",
        cascade="all, delete-orphan",
        order_by="MasterDelivery.delivery_number",
    )
    workflow_events: Mapped[list["WorkflowEvent"]] = relationship(  # noqa: F821
        "WorkflowEvent",
        back_populates="track",
        cascade="all, delete-orphan",
        order_by="WorkflowEvent.created_at",
    )
    discussions: Mapped[list["TrackDiscussion"]] = relationship(  # noqa: F821
        "TrackDiscussion",
        back_populates="track",
        cascade="all, delete-orphan",
        order_by="TrackDiscussion.created_at",
    )
    stage_assignments: Mapped[list["StageAssignment"]] = relationship(  # noqa: F821
        "StageAssignment",
        back_populates="track",
        cascade="all, delete-orphan",
    )
    reopen_requests: Mapped[list["ReopenRequest"]] = relationship(  # noqa: F821
        "ReopenRequest",
        back_populates="track",
        cascade="all, delete-orphan",
    )
    source_followup_requests: Mapped[list["SourceFollowupRequest"]] = relationship(  # noqa: F821
        "SourceFollowupRequest",
        back_populates="track",
        cascade="all, delete-orphan",
    )
    premaster_handoffs: Mapped[list["PremasterHandoff"]] = relationship(  # noqa: F821
        "PremasterHandoff",
        back_populates="track",
        cascade="all, delete-orphan",
        order_by="PremasterHandoff.created_at, PremasterHandoff.id",
    )
    playback_preferences: Mapped[list["TrackPlaybackPreference"]] = relationship(  # noqa: F821
        "TrackPlaybackPreference",
        back_populates="track",
        cascade="all, delete-orphan",
    )
    share_links: Mapped[list["TrackShareLink"]] = relationship(  # noqa: F821
        "TrackShareLink",
        back_populates="track",
        cascade="all, delete-orphan",
        order_by="TrackShareLink.created_at.desc()",
    )
    share_links: Mapped[list["TrackShareLink"]] = relationship(  # noqa: F821
        "TrackShareLink",
        back_populates="track",
        cascade="all, delete-orphan",
        order_by="TrackShareLink.created_at.desc()",
    )

    def __repr__(self) -> str:
        return f"<Track(id={self.id}, title='{self.title}', status='{self.status}')>"
