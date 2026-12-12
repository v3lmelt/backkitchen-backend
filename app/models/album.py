from datetime import date, datetime, timezone

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

ALBUM_ARCHIVE_RETENTION_DAYS = 14


class Album(Base):
    __tablename__ = "albums"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    cover_color: Mapped[str] = mapped_column(String(7), nullable=False, default="#8b5cf6")
    producer_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("users.id"), nullable=True)
    mastering_engineer_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=True
    )
    release_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    catalog_number: Mapped[str | None] = mapped_column(String(50), nullable=True)
    circle_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("circles.id"), nullable=True, index=True
    )
    circle_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    genres: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON array of strings
    cover_image: Mapped[str | None] = mapped_column(String(500), nullable=True)
    quick_followup_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="0",
    )
    auto_add_circle_members: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="0",
    )
    deadline: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    phase_deadlines: Mapped[str | None] = mapped_column(Text, nullable=True)
    webhook_config: Mapped[str | None] = mapped_column(Text, nullable=True)
    workflow_config: Mapped[str | None] = mapped_column(Text, nullable=True)
    audio_specs: Mapped[str | None] = mapped_column(Text, nullable=True)
    premaster_spec: Mapped[str | None] = mapped_column(Text, nullable=True)
    workflow_template_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("workflow_templates.id", name="fk_album_workflow_template"),
        nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    archived_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, default=None, index=True
    )

    tracks: Mapped[list["Track"]] = relationship(  # noqa: F821
        "Track", back_populates="album", cascade="all, delete-orphan"
    )
    producer: Mapped["User | None"] = relationship(  # noqa: F821
        "User", foreign_keys=[producer_id]
    )
    mastering_engineer: Mapped["User | None"] = relationship(  # noqa: F821
        "User", foreign_keys=[mastering_engineer_id]
    )
    members: Mapped[list["AlbumMember"]] = relationship(  # noqa: F821
        "AlbumMember", back_populates="album", cascade="all, delete-orphan"
    )
    circle: Mapped["Circle | None"] = relationship(  # noqa: F821
        "Circle", foreign_keys=[circle_id]
    )
    workflow_template: Mapped["WorkflowTemplate | None"] = relationship(  # noqa: F821
        "WorkflowTemplate", foreign_keys=[workflow_template_id]
    )
    webhook_deliveries: Mapped[list["WebhookDelivery"]] = relationship(  # noqa: F821
        "WebhookDelivery", back_populates="album", cascade="all, delete-orphan"
    )
    invite_codes: Mapped[list["AlbumInviteCode"]] = relationship(
        "AlbumInviteCode", back_populates="album", cascade="all, delete-orphan"
    )

    def __repr__(self) -> str:
        return f"<Album(id={self.id}, title='{self.title}')>"


class AlbumInviteCode(Base):
    __tablename__ = "album_invite_codes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    album_id: Mapped[int] = mapped_column(Integer, ForeignKey("albums.id"), nullable=False, index=True)
    code: Mapped[str] = mapped_column(String(16), unique=True, index=True, nullable=False)
    role: Mapped[str] = mapped_column(String(30), nullable=False, default="member")
    join_circle: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="0",
    )
    created_by: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default="1",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc), nullable=False
    )

    album: Mapped["Album"] = relationship("Album", back_populates="invite_codes")
    created_by_user: Mapped["User"] = relationship("User", foreign_keys=[created_by])  # noqa: F821
