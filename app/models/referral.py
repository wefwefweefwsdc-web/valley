"""
Telegram referral campaign: required channels, bot users and their invites.

A TelegramUser's `campaign_id` is the campaign that was running when they first
started the bot. Invites are counted from the invitee side: an invite belongs to
the invitee's campaign and counts while `referral_status == "counted"`.
"""

from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.base import TimestampMixin

# referral_status values
REFERRAL_PENDING = "pending"  # started through a link, not yet subscribed to every channel
REFERRAL_COUNTED = "counted"  # subscribed to every channel: counts for the referrer
REFERRAL_REVOKED = "revoked"  # left a channel after being counted


class ReferralCampaign(Base, TimestampMixin):
    __tablename__ = "referral_campaigns"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    required_invites: Mapped[int] = mapped_column(Integer, default=5, server_default="5")

    prize_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    rules_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    welcome_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The day of the private group's mock exam, announced by the bot and the leaderboard
    mock_date: Mapped[date | None] = mapped_column(Date, nullable=True)

    private_group_chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    private_group_invite_link: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Telegram file_id of the referral card photo, cached after the first upload
    photo_file_id: Mapped[str | None] = mapped_column(String(255), nullable=True)

    last_recheck_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_recheck_stats: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)

    finalized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    winner_tg_user_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey(
            "telegram_users.id",
            ondelete="SET NULL",
            use_alter=True,
            name="fk_referral_campaigns_winner_tg_user_id",
        ),
        nullable=True,
    )

    # Frozen at finalize, one entry per prize: place, tg_user_id, names, invites, prize
    podium: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, nullable=True)

    channels: Mapped[list["ReferralChannel"]] = relationship(
        back_populates="campaign",
        cascade="all, delete-orphan",
        order_by="ReferralChannel.sort_order, ReferralChannel.id",
    )
    winner: Mapped["TelegramUser | None"] = relationship(foreign_keys=[winner_tg_user_id])


class ReferralChannel(Base, TimestampMixin):
    __tablename__ = "referral_channels"
    __table_args__ = (
        UniqueConstraint("campaign_id", "chat_id", name="uq_referral_channels_campaign_chat"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    campaign_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("referral_campaigns.id", ondelete="CASCADE"), nullable=False, index=True
    )
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    username: Mapped[str | None] = mapped_column(String(100), nullable=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    join_url: Mapped[str] = mapped_column(String(255), nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")

    campaign: Mapped[ReferralCampaign] = relationship(back_populates="channels")


class TelegramUser(Base, TimestampMixin):
    __tablename__ = "telegram_users"
    __table_args__ = (
        Index(
            "ix_telegram_users_campaign_status_referrer",
            "campaign_id",
            "referral_status",
            "referred_by_id",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tg_id: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False, index=True)
    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    first_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    language_code: Mapped[str | None] = mapped_column(String(10), nullable=True)

    ref_code: Mapped[str] = mapped_column(String(16), unique=True, nullable=False, index=True)
    campaign_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("referral_campaigns.id", ondelete="SET NULL"), nullable=True
    )
    referred_by_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("telegram_users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    referral_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    counted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    subscribed_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    group_access_granted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    group_joined_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    is_blocked: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    is_disqualified: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    disqualified_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)

    user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    referred_by: Mapped["TelegramUser | None"] = relationship(
        remote_side="TelegramUser.id", foreign_keys=[referred_by_id]
    )

    @property
    def full_name(self) -> str:
        return " ".join(p for p in (self.first_name, self.last_name) if p) or "Unknown"
