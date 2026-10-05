"""Schemas for the Telegram referral campaign and the public invite leaderboard."""

from datetime import UTC, date, datetime
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, Field, field_validator, model_validator

from app.schemas.base import BaseSchema


def _utc(value: datetime) -> datetime:
    # SQLite (tests, local runs) and some clients give naive datetimes; they are UTC
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


UTCDateTime = Annotated[datetime, AfterValidator(_utc)]

# ===== Admin: campaigns and channels =====


class ReferralChannelResponse(BaseSchema):
    id: int
    chat_id: int
    username: str | None = None
    title: str
    join_url: str
    sort_order: int = 0
    is_active: bool = True


class ReferralCampaignBase(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    starts_at: UTCDateTime | None = None
    ends_at: UTCDateTime | None = None
    required_invites: int = Field(default=5, ge=1, le=100)
    # One prize per line, 1st place first
    prize_text: str | None = Field(default=None, max_length=500)
    rules_text: str | None = Field(default=None, max_length=3000)
    welcome_text: str | None = Field(default=None, max_length=1000)
    mock_date: date | None = None

    @model_validator(mode="after")
    def _dates_in_order(self):
        if self.starts_at and self.ends_at and self.ends_at <= self.starts_at:
            raise ValueError("ends_at must be after starts_at")
        return self


class ReferralCampaignCreate(ReferralCampaignBase):
    pass


class ReferralCampaignUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    starts_at: UTCDateTime | None = None
    ends_at: UTCDateTime | None = None
    required_invites: int | None = Field(default=None, ge=1, le=100)
    prize_text: str | None = Field(default=None, max_length=500)
    rules_text: str | None = Field(default=None, max_length=3000)
    welcome_text: str | None = Field(default=None, max_length=1000)
    mock_date: date | None = None


class CampaignWinner(BaseSchema):
    id: int
    tg_id: int
    username: str | None = None
    full_name: str


class ReferralCampaignResponse(BaseSchema):
    id: int
    title: str
    is_active: bool
    starts_at: UTCDateTime | None = None
    ends_at: UTCDateTime | None = None
    required_invites: int
    prize_text: str | None = None
    rules_text: str | None = None
    welcome_text: str | None = None
    mock_date: date | None = None
    private_group_chat_id: int | None = None
    private_group_invite_link: str | None = None
    last_recheck_at: UTCDateTime | None = None
    last_recheck_stats: dict[str, Any] | None = None
    finalized_at: UTCDateTime | None = None
    winner_tg_user_id: int | None = None
    winner: CampaignWinner | None = None
    podium: list[dict[str, Any]] | None = None
    channels: list[ReferralChannelResponse] = []
    created_at: UTCDateTime

    @field_validator("channels")
    @classmethod
    def _live_channels(cls, value: list[ReferralChannelResponse]) -> list[ReferralChannelResponse]:
        # A channel removed from an unfinished campaign stays as an inactive row
        return [c for c in value if c.is_active]


class ChatRefRequest(BaseModel):
    """A channel or group, given as @username, a t.me link, or a numeric chat id."""

    chat: str = Field(min_length=2, max_length=255)


JOIN_URL_PREFIXES = ("https://t.me/", "https://telegram.me/", "tg://")


class ChannelAddRequest(ChatRefRequest):
    join_url: str | None = Field(default=None, max_length=255)
    title: str | None = Field(default=None, max_length=255)

    @field_validator("join_url")
    @classmethod
    def _telegram_link(cls, value: str | None) -> str | None:
        # Shown to every participant as a button, so it must lead to Telegram
        value = (value or "").strip()
        if not value:
            return None
        if not value.lower().startswith(JOIN_URL_PREFIXES):
            raise ValueError("The join link must be a Telegram link (https://t.me/...)")
        return value


class ChannelCheckResult(BaseModel):
    channel_id: int | None = None  # None for the private group
    kind: str = "channel"  # "channel" or "group"
    chat_id: int
    title: str
    ok: bool
    detail: str | None = None


# ===== Admin: participants =====


class ParticipantResponse(BaseModel):
    id: int
    tg_id: int
    username: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    counted: int = 0
    pending: int = 0
    revoked: int = 0
    is_qualified: bool = False
    is_disqualified: bool = False
    disqualified_reason: str | None = None
    is_blocked: bool = False
    subscribed_verified_at: UTCDateTime | None = None
    group_access_granted_at: UTCDateTime | None = None
    group_joined_at: UTCDateTime | None = None
    referred_by_name: str | None = None
    created_at: UTCDateTime


class ParticipantListResponse(BaseModel):
    items: list[ParticipantResponse]
    total: int
    page: int
    page_size: int


class InviteeResponse(BaseSchema):
    id: int
    tg_id: int
    username: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    referral_status: str | None = None
    counted_at: UTCDateTime | None = None
    revoked_at: UTCDateTime | None = None
    created_at: UTCDateTime


class DisqualifyRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=255)


class CampaignJobStatus(BaseModel):
    """State of the background re-check or finalize job."""

    running: bool
    kind: str | None = None  # "recheck" or "finalize"
    checked: int = 0
    total: int = 0
    error: str | None = None
    last_recheck_at: UTCDateTime | None = None
    last_recheck_stats: dict[str, Any] | None = None
    finalized_at: UTCDateTime | None = None


class CampaignStatsResponse(BaseModel):
    participants: int
    subscribed: int
    pending: int
    counted: int
    revoked: int
    qualified: int
    blocked: int
    disqualified: int


# ===== Public leaderboard =====


class PublicCampaign(BaseModel):
    id: int
    title: str
    prize_text: str | None = None
    prizes: list[str] = []  # by place, 1st first
    mock_date: date | None = None  # only while it's upcoming
    required_invites: int
    starts_at: UTCDateTime | None = None
    ends_at: UTCDateTime | None = None
    is_accepting: bool
    finalized_at: UTCDateTime | None = None


class LeaderboardEntry(BaseModel):
    rank: int
    name: str  # masked, e.g. "Azizbek M."
    invites: int


class PodiumEntry(LeaderboardEntry):
    """A frozen prize winner; `rank` is the place won."""

    prize: str


class LeaderboardResponse(BaseModel):
    campaign: PublicCampaign | None = None
    bot_url: str | None = None
    entries: list[LeaderboardEntry] = []
    total_participants: int = 0
    total_invites: int = 0
    winner: LeaderboardEntry | None = None
    winners: list[PodiumEntry] = []  # once finalized, one per prize
    updated_at: UTCDateTime
