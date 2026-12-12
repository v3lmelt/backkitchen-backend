from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.user import UserRead
from app.schemas.workflow import WorkflowConfigSchema, WorkflowEventRead
from app.schemas.audio_analysis import AudioSpecs



class AlbumMemberRead(BaseModel):
    id: int
    user_id: int
    created_at: datetime
    user: UserRead


class AlbumBase(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    description: str | None = None
    cover_color: str = Field(default="#8b5cf6", pattern=r"^#[0-9a-fA-F]{6}$")


class AlbumCreate(AlbumBase):
    release_date: date | None = None
    catalog_number: str | None = Field(default=None, max_length=50)
    circle_id: int | None = None
    circle_name: str | None = Field(default=None, max_length=200)
    quick_followup_enabled: bool = False
    auto_add_circle_members: bool = False
    genres: list[str] | None = None
    mastering_engineer_id: int | None = None
    member_ids: list[int] = Field(default_factory=list)
    deadline: datetime | None = None
    phase_deadlines: dict[str, str] | None = None
    workflow_config: "WorkflowConfigSchema | None" = None
    workflow_template_id: int | None = None


class AlbumMetadataUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    release_date: date | None = None
    catalog_number: str | None = Field(default=None, max_length=50)
    circle_name: str | None = Field(default=None, max_length=200)
    quick_followup_enabled: bool | None = None
    auto_add_circle_members: bool | None = None
    genres: list[str] | None = None


class AlbumTeamUpdate(BaseModel):
    mastering_engineer_id: int | None = None
    member_ids: list[int] = []


class AlbumSummary(BaseModel):
    id: int
    title: str
    cover_color: str
    cover_image: str | None = None
    circle_name: str | None = None
    catalog_number: str | None = None

    model_config = ConfigDict(from_attributes=True)


class InvitationCreate(BaseModel):
    user_id: int


class InvitationRead(BaseModel):
    id: int
    album_id: int
    user_id: int
    invited_by_user_id: int
    status: str
    created_at: datetime
    album: AlbumSummary | None = None
    user: UserRead | None = None
    invited_by_user: UserRead | None = None

    model_config = ConfigDict(from_attributes=True)


class AlbumDeadlineUpdate(BaseModel):
    deadline: datetime | None = None
    phase_deadlines: dict[str, str] | None = None


class AlbumRead(AlbumBase):
    id: int
    release_date: date | None = None
    catalog_number: str | None = None
    circle_id: int | None = None
    circle_name: str | None = None
    quick_followup_enabled: bool
    auto_add_circle_members: bool = False
    genres: list[str] | None = None
    cover_image: str | None = None
    producer_id: int | None = None
    mastering_engineer_id: int | None = None
    viewer_is_album_manager: bool = False
    viewer_can_force_track_status: bool = False
    viewer_circle_role: str | None = None
    deadline: datetime | None = None
    phase_deadlines: dict[str, str] | None = None
    workflow_config: "WorkflowConfigSchema | None" = None
    audio_specs: AudioSpecs = Field(default_factory=AudioSpecs)
    workflow_template_id: int | None = None
    workflow_template_name: str | None = None
    created_at: datetime
    updated_at: datetime
    archived_at: datetime | None = None
    is_completed: bool = False
    track_count: int = 0
    total_tracks: int = 0
    by_status: dict[str, int] = Field(default_factory=dict)
    open_issues: int = 0
    recent_events: list["WorkflowEventRead"] = Field(default_factory=list)
    overdue_track_count: int = 0
    producer: UserRead | None = None
    mastering_engineer: UserRead | None = None
    members: list[AlbumMemberRead] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class AlbumStats(BaseModel):
    is_completed: bool = False
    total_tracks: int
    by_status: dict[str, int]
    open_issues: int
    recent_events: list[WorkflowEventRead]
    deadline: datetime | None = None
    overdue_track_count: int = 0


class WebhookConfig(BaseModel):
    url: str = ""
    enabled: bool = False
    events: list[str] = []
    type: str = "generic"
    secret: str = ""
    app_id: str = ""
    app_secret: str = ""
    filter_user_ids: list[int] = []
    email_enabled: bool = False
    email_events: list[str] = []


class WebhookDeliveryRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    event_type: str
    success: bool
    status_code: int | None
    target_url: str
    error_detail: str | None
    created_at: datetime


class AlbumCircleSyncResponse(BaseModel):
    added_count: int
    total_member_count: int
    album: AlbumRead


class BlockerTrackItem(BaseModel):
    track_id: int
    track_title: str
    track_number: int | None = None
    album_id: int
    album_title: str
    status: str
    stage_label: str
    reason_key: str
    updated_at: datetime


class BlockerPersonGroup(BaseModel):
    person_key: str
    user_id: int | None = None
    display_name: str
    avatar_image: str | None = None
    is_external: bool = False
    track_count: int
    last_reminded_at: datetime | None = None
    items: list[BlockerTrackItem] = Field(default_factory=list)


class BlockerRemindRequest(BaseModel):
    user_id: int
    album_id: int | None = None


class BlockerRemindResponse(BaseModel):
    reminded: bool
    track_count: int
    last_reminded_at: datetime


class AlbumInviteCodeCreate(BaseModel):
    role: Literal["member", "mastering_engineer"] = "member"
    expires_in_days: int = Field(default=7, ge=1, le=90)
    join_circle: bool = False


class AlbumInviteCodeRead(BaseModel):
    id: int
    album_id: int
    code: str
    role: str
    join_circle: bool
    expires_at: datetime
    is_active: bool
    created_at: datetime
    created_by_user: UserRead

    model_config = ConfigDict(from_attributes=True)


class AlbumInviteCodePreviewRead(BaseModel):
    code: str
    album_id: int
    album_title: str
    album_cover_color: str
    album_cover_image: str | None = None
    album_description: str | None = None
    circle_id: int | None = None
    circle_name: str | None = None
    role: str
    join_circle: bool = False
    has_mastering_engineer: bool = False
    expires_at: datetime
    member_count: int = 0


class JoinAlbumRequest(BaseModel):
    code: str = Field(..., min_length=1, max_length=16)


class JoinAlbumResponse(BaseModel):
    album_id: int
    album_title: str
    joined_album: bool = True
    already_album_member: bool = False
    assigned_mastering_engineer: bool = False
    mastering_slot_occupied: bool = False
    joined_circle: bool = False
    circle_id: int | None = None
