from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.models.issue import IssueSeverity, IssueStatus
from app.schemas.issue import IssueMarkerRead


class TrackShareLinkCreate(BaseModel):
    expires_in_days: Literal[7, 30] | None = 30
    allow_master: bool = True


class TrackShareLinkRead(BaseModel):
    id: int
    track_id: int
    token: str
    allow_master: bool
    expires_at: datetime | None = None
    revoked_at: datetime | None = None
    access_count: int = 0
    last_accessed_at: datetime | None = None
    created_at: datetime
    is_active: bool = True

    model_config = ConfigDict(from_attributes=True)


class SharedCommentRead(BaseModel):
    id: int
    author_name: str
    is_anonymous: bool = False
    content: str
    is_status_note: bool = False
    old_status: str | None = None
    new_status: str | None = None
    images: list[str] = []
    created_at: datetime


class SharedIssueRead(BaseModel):
    id: int
    local_number: int
    phase: str
    severity: IssueSeverity
    status: IssueStatus
    title: str = ""
    description: str
    author_name: str
    is_anonymous: bool = False
    source_version_number: int | None = None
    master_delivery_number: int | None = None
    markers: list[IssueMarkerRead] = []
    images: list[str] = []
    comments: list[SharedCommentRead] = []
    created_at: datetime


class SharedTrackView(BaseModel):
    track_id: int
    title: str
    artist: str
    album_title: str
    album_cover_image: str | None = None
    album_cover_color: str = "#8b5cf6"
    track_number: int | None = None
    bpm: str | None = None
    original_title: str | None = None
    original_artist: str | None = None
    status: str
    stage_label: str
    version: int
    duration: float | None = None
    author_notes: str | None = None
    has_source_audio: bool = False
    source_audio_url: str | None = None
    has_master_audio: bool = False
    master_audio_url: str | None = None
    master_delivery_number: int | None = None
    master_delivery_message: str | None = None
    expires_at: datetime | None = None
    issues: list[SharedIssueRead] = []
