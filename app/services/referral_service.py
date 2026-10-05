"""
Referral campaign rules, shared by the Telegram bot and the web API.

An invite counts when a *new* Telegram user starts the bot through someone's link
and is subscribed to every required channel. Leaving a channel revokes the credit;
rejoining restores it with a fresh `counted_at`, so leaving and rejoining can never
win a tie. Everything here takes the bot as an argument so tests can pass a fake.
"""

import asyncio
import logging
import re
import secrets
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any

from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
)
from sqlalchemy import ColumnElement, and_, case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload
from sqlalchemy.orm.attributes import set_committed_value

from app.models.referral import (
    REFERRAL_COUNTED,
    REFERRAL_PENDING,
    REFERRAL_REVOKED,
    ReferralCampaign,
    ReferralChannel,
    TelegramUser,
)

logger = logging.getLogger(__name__)

MEMBER_STATUSES = {"creator", "administrator", "member"}
ADMIN_STATUSES = {"creator", "administrator"}

_REF_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
_REF_CODE_RE = re.compile(r"^[a-z0-9]{6,16}$")
# Telegram answers these when the *user* is unknown, which just means "not a member"
_USER_NOT_FOUND = ("user not found", "participant_id_invalid", "member not found")

# Uzbekistan has no DST
TASHKENT = timezone(timedelta(hours=5), "Tashkent")

# By place, 1st first. An admin's `prize_text` (one prize per line) replaces them.
DEFAULT_PRIZES = (
    "Free SAT seat ($111)",
    "Desmos Bootcamp + Telegram Premium",
    "Telegram Premium",
)
MAX_PRIZES = 10
# "1) ", "2. ", "- ", "🥇 " and the like, which admins may type in front of a prize
_PRIZE_BULLET_RE = re.compile(r"^\s*(?:\d{1,2}\s*[).:-]|[-•*🥇🥈🥉])\s+")


class ChannelCheckError(Exception):
    """A required chat can't be checked (not found, bot not admin, Telegram down)."""

    def __init__(self, chat_id: int, detail: str):
        super().__init__(f"chat {chat_id}: {detail}")
        self.chat_id = chat_id
        self.detail = detail


@dataclass
class TgProfile:
    tg_id: int
    username: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    language_code: str | None = None


@dataclass
class Notice:
    """A message the bot should send. The bot layer turns `kind` into text."""

    tg_id: int
    kind: str  # invite_counted | qualified | invite_revoked | subscription_confirmed
    params: dict[str, Any] = field(default_factory=dict)


@dataclass
class LeaderRow:
    rank: int
    user: TelegramUser
    invites: int


def utcnow() -> datetime:
    return datetime.now(UTC)


def as_utc(dt: datetime) -> datetime:
    """SQLite hands datetimes back naive; treat those as UTC."""
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def same_time(a: datetime | None, b: datetime | None) -> bool:
    """`a == b`, but a naive time read back from SQLite equals the aware one it stored."""
    if a is None or b is None:
        return a is b
    return as_utc(a) == as_utc(b)


def mask_name(first_name: str | None, last_name: str | None) -> str:
    """Public display name: first word plus the initial of the second, e.g. "Azizbek M."."""
    words = f"{first_name or ''} {last_name or ''}".split()
    if not words:
        return "Participant"
    name = words[0][:20]
    if len(words) > 1 and words[1][0].isalpha():
        name += f" {words[1][0].upper()}."
    return name


def prizes(campaign: ReferralCampaign) -> list[str]:
    """The prizes by place, 1st first: one per line of `prize_text`, else the defaults."""
    lines = (
        _PRIZE_BULLET_RE.sub("", line).strip() for line in (campaign.prize_text or "").splitlines()
    )
    return [line for line in lines if line][:MAX_PRIZES] or list(DEFAULT_PRIZES)


def upcoming_mock_date(campaign: ReferralCampaign, now: datetime | None = None) -> date | None:
    """The mock day, until it has passed in Tashkent."""
    today = as_utc(now or utcnow()).astimezone(TASHKENT).date()
    day = campaign.mock_date
    return day if day and day >= today else None


# ===== Campaign lookups =====


async def get_campaign(session: AsyncSession, campaign_id: int) -> ReferralCampaign | None:
    result = await session.execute(
        select(ReferralCampaign)
        .options(selectinload(ReferralCampaign.channels), selectinload(ReferralCampaign.winner))
        .where(ReferralCampaign.id == campaign_id)
    )
    return result.scalar_one_or_none()


async def get_active_campaign(session: AsyncSession) -> ReferralCampaign | None:
    result = await session.execute(
        select(ReferralCampaign)
        .options(selectinload(ReferralCampaign.channels))
        .where(ReferralCampaign.is_active.is_(True))
        .order_by(ReferralCampaign.id.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def get_public_campaign(session: AsyncSession) -> ReferralCampaign | None:
    """The campaign the public leaderboard shows: the active one, else the latest finalized."""
    campaign = await get_active_campaign(session)
    if campaign:
        return campaign
    result = await session.execute(
        select(ReferralCampaign)
        .options(selectinload(ReferralCampaign.channels))
        .where(ReferralCampaign.finalized_at.isnot(None))
        .order_by(ReferralCampaign.finalized_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def get_group_campaign(session: AsyncSession, chat_id: int) -> ReferralCampaign | None:
    """The campaign whose private group this chat is: the active one if it uses it, else
    the latest that did, so qualified users still get in after it ends or is paused."""
    campaign = await get_active_campaign(session)
    if campaign and campaign.private_group_chat_id == chat_id:
        return campaign
    result = await session.execute(
        select(ReferralCampaign)
        .options(selectinload(ReferralCampaign.channels))
        .where(ReferralCampaign.private_group_chat_id == chat_id)
        .order_by(ReferralCampaign.id.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


def active_channels(campaign: ReferralCampaign | None) -> list[ReferralChannel]:
    if campaign is None:
        return []
    return [c for c in campaign.channels if c.is_active]


def channels_for(
    channels: Sequence[ReferralChannel], since: datetime | None
) -> list[ReferralChannel]:
    """The channels that were already required at `since`. A channel added mid-campaign
    binds only invites counted (and users verified) after it was added, so it can't take
    away credit earned under the old list. With no `since`, every channel applies."""
    if since is None:
        return list(channels)
    since = as_utc(since)
    return [c for c in channels if c.created_at is None or as_utc(c.created_at) <= since]


def is_accepting(campaign: ReferralCampaign | None, now: datetime | None = None) -> bool:
    """Whether new invite credits can be earned right now."""
    if campaign is None or not campaign.is_active or campaign.finalized_at is not None:
        return False
    now = now or utcnow()
    if campaign.starts_at and now < as_utc(campaign.starts_at):
        return False
    if campaign.ends_at and now >= as_utc(campaign.ends_at):
        return False
    return True


# ===== Telegram checks =====


def _status(member: Any) -> str:
    status = getattr(member, "status", "")
    return getattr(status, "value", status)


def is_member_status(member: Any) -> bool:
    status = _status(member)
    if status in MEMBER_STATUSES:
        return True
    return status == "restricted" and bool(getattr(member, "is_member", False))


async def is_member(bot: Any, chat_id: int, tg_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id=chat_id, user_id=tg_id)
    except TelegramBadRequest as e:
        if any(s in e.message.lower() for s in _USER_NOT_FOUND):
            return False
        raise ChannelCheckError(chat_id, e.message) from e
    except TelegramForbiddenError as e:
        raise ChannelCheckError(chat_id, "the bot was removed from this chat") from e
    except TelegramAPIError as e:
        raise ChannelCheckError(chat_id, e.message) from e
    return is_member_status(member)


async def check_membership(
    bot: Any, tg_id: int, channels: Sequence[ReferralChannel], delay: float = 0.0
) -> tuple[bool, list[ReferralChannel]]:
    """Return (subscribed to all, channels still missing)."""
    missing = []
    for channel in channels:
        if not await is_member(bot, channel.chat_id, tg_id):
            missing.append(channel)
        if delay:
            await asyncio.sleep(delay)
    return not missing, missing


async def bot_admin_status(
    bot: Any, chat_id: int, need_invite_rights: bool = False
) -> tuple[bool, str | None]:
    """Is the bot an admin in this chat (with invite rights, for the private group)?"""
    try:
        member = await bot.get_chat_member(chat_id=chat_id, user_id=bot.id)
    except TelegramAPIError as e:
        return False, e.message
    status = _status(member)
    if status not in ADMIN_STATUSES:
        return False, "the bot is not an admin here"
    if (
        need_invite_rights
        and status != "creator"
        and not getattr(member, "can_invite_users", False)
    ):
        return False, "the bot needs the 'Invite users via link' right"
    return True, None


# ===== Starting and counting =====


async def get_tg_user(session: AsyncSession, tg_id: int) -> TelegramUser | None:
    return await session.scalar(select(TelegramUser).where(TelegramUser.tg_id == tg_id))


async def _new_ref_code(session: AsyncSession) -> str:
    while True:
        code = "".join(secrets.choice(_REF_ALPHABET) for _ in range(8))
        if not await session.scalar(select(TelegramUser.id).where(TelegramUser.ref_code == code)):
            return code


def _apply_profile(user: TelegramUser, profile: TgProfile) -> None:
    user.username = (profile.username or None) and profile.username[:64]
    user.first_name = (profile.first_name or None) and profile.first_name[:128]
    user.last_name = (profile.last_name or None) and profile.last_name[:128]
    user.language_code = (profile.language_code or None) and profile.language_code[:10]


async def register_start(
    session: AsyncSession,
    profile: TgProfile,
    payload: str | None,
    campaign: ReferralCampaign | None,
    now: datetime | None = None,
) -> tuple[TelegramUser, bool]:
    """Record a /start. The referrer is attributed only on a user's very first start."""
    now = now or utcnow()
    user = await get_tg_user(session, profile.tg_id)
    created = user is None
    if user is None:
        user = TelegramUser(
            tg_id=profile.tg_id,
            ref_code=await _new_ref_code(session),
            campaign_id=campaign.id if campaign else None,
        )
        code = (payload or "").strip().lower()
        if _REF_CODE_RE.match(code) and is_accepting(campaign, now):
            referrer = await session.scalar(
                select(TelegramUser).where(TelegramUser.ref_code == code)
            )
            if referrer is not None and referrer.tg_id != profile.tg_id:
                user.referred_by_id = referrer.id
                user.referral_status = REFERRAL_PENDING
        session.add(user)

    _apply_profile(user, profile)
    user.last_seen_at = now
    user.is_blocked = False
    await session.flush()
    return user, created


def _can_count(campaign: ReferralCampaign, status: str | None, now: datetime) -> bool:
    """A new invite counts only while the campaign runs. A revoked one (the friend left a
    channel and came back) is restored until the results are frozen."""
    if status == REFERRAL_PENDING:
        return is_accepting(campaign, now)
    if status == REFERRAL_REVOKED:
        return campaign.is_active and campaign.finalized_at is None
    return False


async def _transition(
    session: AsyncSession, user: TelegramUser, expected: str | None, **values: Any
) -> bool:
    """Change an invite's state only if nobody changed it in the meantime (the bot handles
    updates concurrently, and a re-check sweep runs for minutes)."""
    result = await session.execute(
        update(TelegramUser)
        .where(TelegramUser.id == user.id, TelegramUser.referral_status == expected)
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        await session.refresh(user)
        return False
    for key, value in values.items():
        set_committed_value(user, key, value)
    return True


async def _lock(session: AsyncSession, user: TelegramUser) -> TelegramUser | None:
    """Re-read the user under a row lock, so a leave and a join for the same user (the bot
    handles updates concurrently) are processed one after the other."""
    return await session.get(TelegramUser, user.id, with_for_update=True, populate_existing=True)


async def confirm_subscription(
    session: AsyncSession,
    user: TelegramUser,
    campaign: ReferralCampaign | None,
    now: datetime | None = None,
) -> list[Notice]:
    """Call once the user is verified to be in every channel. Safe to call repeatedly."""
    _, notices = await _confirm(session, user, campaign, now)
    return notices


async def _confirm(
    session: AsyncSession,
    user: TelegramUser,
    campaign: ReferralCampaign | None,
    now: datetime | None = None,
) -> tuple[bool, list[Notice]]:
    """Returns whether this call counted the invite, and the notices to send."""
    now = now or utcnow()
    notices: list[Notice] = []
    if user.subscribed_verified_at is None:
        user.subscribed_verified_at = now
    await session.flush()

    if (
        campaign is None
        or user.campaign_id != campaign.id
        or user.referred_by_id is None
        or not _can_count(campaign, user.referral_status, now)
    ):
        return False, notices

    restored = user.referral_status == REFERRAL_REVOKED
    if not await _transition(
        session,
        user,
        user.referral_status,
        referral_status=REFERRAL_COUNTED,
        counted_at=now,
        revoked_at=None,
    ):
        return False, notices

    # Locked so two invites confirmed at the same moment are counted one after the other;
    # otherwise both can see 4/5 and nobody gets the one-time "qualified" message
    referrer = await session.get(
        TelegramUser, user.referred_by_id, with_for_update=True, populate_existing=True
    )
    if referrer is None or referrer.is_disqualified:
        return True, notices

    count = await invite_count(session, campaign.id, referrer.id)
    notices.append(
        Notice(
            referrer.tg_id,
            "invite_counted",
            {
                "name": mask_name(user.first_name, user.last_name),
                "count": count,
                "required": campaign.required_invites,
                "restored": restored,
            },
        )
    )
    if (
        count >= campaign.required_invites
        and referrer.group_access_granted_at is None
        and campaign.private_group_invite_link
    ):
        referrer.group_access_granted_at = now
        notices.append(
            Notice(
                referrer.tg_id,
                "qualified",
                {"count": count, "link": campaign.private_group_invite_link},
            )
        )
    await session.flush()
    return True, notices


async def handle_member_left(
    session: AsyncSession,
    bot: Any,
    campaign: ReferralCampaign | None,
    tg_id: int,
    now: datetime | None = None,
) -> list[Notice]:
    """A user left a required channel: a counted invite stops counting."""
    user = await get_tg_user(session, tg_id)
    if (
        user is None
        or campaign is None
        or campaign.finalized_at is not None
        or user.campaign_id != campaign.id
        or user.referral_status is None  # never referred, and that can't change
    ):
        return []

    # The status is read only under the lock: a join handled at the same moment may be
    # restoring this invite, and reading before the lock would miss that
    user = await _lock(session, user)
    if user is None or user.referral_status != REFERRAL_COUNTED:
        return []
    # A quick leave-and-rejoin may have had its join handled first (it saw the invite
    # still counted and did nothing); don't revoke someone who is back in every channel.
    # Leaving a channel added after this invite counted doesn't revoke it either.
    try:
        back_in, _ = await check_membership(
            bot, tg_id, channels_for(active_channels(campaign), user.counted_at)
        )
    except ChannelCheckError:
        back_in = False  # can't tell; go by the leave event, a rejoin restores it
    if back_in:
        return []

    if not await _transition(
        session,
        user,
        REFERRAL_COUNTED,
        referral_status=REFERRAL_REVOKED,
        revoked_at=now or utcnow(),
    ):
        return []

    referrer = await session.get(TelegramUser, user.referred_by_id) if user.referred_by_id else None
    if referrer is None:
        return []
    count = await invite_count(session, campaign.id, referrer.id)
    return [
        Notice(
            referrer.tg_id,
            "invite_revoked",
            {
                "name": mask_name(user.first_name, user.last_name),
                "count": count,
                "required": campaign.required_invites,
            },
        )
    ]


async def handle_member_joined(
    session: AsyncSession,
    bot: Any,
    campaign: ReferralCampaign | None,
    tg_id: int,
    now: datetime | None = None,
) -> list[Notice]:
    """A user joined a required channel: count (or restore) their invite once all are joined."""
    user = await get_tg_user(session, tg_id)
    if (
        user is None
        or campaign is None
        or user.campaign_id != campaign.id
        or user.referral_status is None  # never referred, and that can't change
    ):
        return []
    # Locked before the status is read: after a quick leave-and-rejoin, the leave may be
    # revoking this invite right now, and the join must wait for it and then restore it
    user = await _lock(session, user)
    if user is None or user.referral_status not in (REFERRAL_PENDING, REFERRAL_REVOKED):
        return []

    ok, _ = await check_membership(bot, tg_id, active_channels(campaign))
    if not ok:
        return []
    first_time = user.referral_status == REFERRAL_PENDING
    counted, notices = await _confirm(session, user, campaign, now)
    # Joining two channels at once gives two join updates; only the one that counted
    # the invite says so
    if first_time and counted:
        notices.append(Notice(user.tg_id, "subscription_confirmed"))
    return notices


# ===== Counting and ranking =====


async def invite_counts(
    session: AsyncSession, campaign_id: int, referrer_id: int
) -> dict[str, int]:
    rows = await session.execute(
        select(TelegramUser.referral_status, func.count())
        .where(TelegramUser.campaign_id == campaign_id, TelegramUser.referred_by_id == referrer_id)
        .group_by(TelegramUser.referral_status)
    )
    counts = {REFERRAL_COUNTED: 0, REFERRAL_PENDING: 0, REFERRAL_REVOKED: 0}
    for status, n in rows:
        if status in counts:
            counts[status] = n
    return counts


async def invite_count(session: AsyncSession, campaign_id: int, referrer_id: int) -> int:
    return (await invite_counts(session, campaign_id, referrer_id))[REFERRAL_COUNTED]


def _ranking(campaign_id: int):
    """Counted invites per referrer, excluding disqualified referrers."""
    invitee = aliased(TelegramUser)
    referrer = aliased(TelegramUser)
    return (
        select(
            invitee.referred_by_id.label("referrer_id"),
            func.count(invitee.id).label("invites"),
            # Ties go to whoever reached their count first
            func.max(invitee.counted_at).label("last_at"),
        )
        .join(referrer, referrer.id == invitee.referred_by_id)
        .where(
            invitee.campaign_id == campaign_id,
            invitee.referral_status == REFERRAL_COUNTED,
            referrer.is_disqualified.is_(False),
        )
        .group_by(invitee.referred_by_id)
        .subquery()
    )


async def leaderboard(
    session: AsyncSession, campaign_id: int, limit: int | None = 50
) -> list[LeaderRow]:
    ranking = _ranking(campaign_id)
    rows = await session.execute(
        select(TelegramUser, ranking.c.invites)
        .join(ranking, ranking.c.referrer_id == TelegramUser.id)
        .order_by(ranking.c.invites.desc(), ranking.c.last_at.asc(), TelegramUser.id.asc())
        .limit(limit)
    )
    return [LeaderRow(rank=i + 1, user=u, invites=n) for i, (u, n) in enumerate(rows.all())]


async def rank_of(
    session: AsyncSession, campaign_id: int, referrer_id: int
) -> tuple[int | None, int]:
    """Return (rank or None if no counted invites, number of ranked referrers)."""
    ranking = _ranking(campaign_id)
    total = await session.scalar(select(func.count()).select_from(ranking)) or 0
    mine = (
        await session.execute(
            select(ranking.c.invites, ranking.c.last_at).where(ranking.c.referrer_id == referrer_id)
        )
    ).first()
    if mine is None:
        return None, total
    ahead = await session.scalar(
        select(func.count())
        .select_from(ranking)
        .where(
            or_(
                ranking.c.invites > mine.invites,
                and_(
                    ranking.c.invites == mine.invites,
                    or_(
                        ranking.c.last_at < mine.last_at,
                        and_(
                            ranking.c.last_at == mine.last_at, ranking.c.referrer_id < referrer_id
                        ),
                    ),
                ),
            )
        )
    )
    return (ahead or 0) + 1, total


async def is_qualified(
    session: AsyncSession, campaign: ReferralCampaign, user: TelegramUser
) -> bool:
    if user.is_disqualified:
        return False
    return await invite_count(session, campaign.id, user.id) >= campaign.required_invites


# ===== Re-check and finalize =====


async def recheck_campaign(
    session: AsyncSession,
    bot: Any,
    campaign: ReferralCampaign,
    progress: Callable[[int, int], Awaitable[None]] | None = None,
    delay: float = 0.05,
    max_revoke_ratio: float = 0.3,
    min_sample: int = 20,
) -> dict[str, Any]:
    """Re-verify every counted invite and revoke the ones who left a channel. An invite is
    held only to the channels that were required when it counted (see `channels_for`).

    Nothing is saved when a channel can't be checked, or when so many invites would be
    revoked (over `max_revoke_ratio` of at least `min_sample`) that a misconfigured
    channel is the likelier explanation than a mass exodus.
    """
    started = utcnow()
    stats: dict[str, Any] = {
        "started_at": started.isoformat(),
        "total": 0,
        "checked": 0,
        "kept": 0,
        "revoked": 0,
        "aborted": False,
        "reason": None,
    }
    if campaign.finalized_at is not None:
        # The results are frozen; a sweep now could only move the published standings
        return {**stats, "aborted": True, "reason": "The campaign is already finalized"}
    channels = active_channels(campaign)

    def _abort(reason: str) -> dict[str, Any]:
        stats["aborted"] = True
        stats["reason"] = reason
        campaign.last_recheck_stats = dict(stats)
        return stats

    for channel in channels:
        ok, detail = await bot_admin_status(bot, channel.chat_id)
        if not ok:
            return _abort(f"{channel.title}: {detail}")

    invitees = (
        await session.scalars(
            select(TelegramUser).where(
                TelegramUser.campaign_id == campaign.id,
                TelegramUser.referral_status == REFERRAL_COUNTED,
            )
        )
    ).all()
    stats["total"] = len(invitees)

    to_revoke: list[tuple[int, datetime | None]] = []
    try:
        for user in invitees:
            ok, _ = await check_membership(
                bot, user.tg_id, channels_for(channels, user.counted_at), delay=delay
            )
            if not ok:
                to_revoke.append((user.id, user.counted_at))
            stats["checked"] += 1
            if progress:
                await progress(stats["checked"], stats["total"])
    except ChannelCheckError as e:
        return _abort(f"Could not check a channel: {e.detail}")

    total = len(invitees)
    if total >= min_sample and len(to_revoke) > max_revoke_ratio * total:
        return _abort(
            f"{len(to_revoke)} of {total} invites would be revoked. "
            "Check the channel setup before re-running."
        )

    # One short transaction per invite, each re-checked live under its row lock. The
    # sweep took minutes, so the user may have come back since; and a join being handled
    # right now waits for the lock and then sees the revocation, so it can restore it.
    now = utcnow()
    revoked = 0
    for user_id, seen_counted_at in to_revoke:
        user = await session.get(
            TelegramUser, user_id, with_for_update=True, populate_existing=True
        )
        # Skip anyone the bot revoked or restored (new counted_at) while the sweep ran
        if (
            user is not None
            and user.referral_status == REFERRAL_COUNTED
            and same_time(user.counted_at, seen_counted_at)
        ):
            try:
                back_in, _ = await check_membership(
                    bot, user.tg_id, channels_for(channels, user.counted_at)
                )
            except ChannelCheckError:
                back_in = True  # can't tell now; keep the invite, the next sweep decides
            if not back_in and await _transition(
                session,
                user,
                REFERRAL_COUNTED,
                referral_status=REFERRAL_REVOKED,
                revoked_at=now,
            ):
                revoked += 1
        await session.commit()
        if delay:
            await asyncio.sleep(delay)
    stats["revoked"] = revoked
    stats["kept"] = total - revoked
    stats["finished_at"] = now.isoformat()
    campaign.last_recheck_at = now
    campaign.last_recheck_stats = dict(stats)
    await session.flush()
    return stats


async def finalize_campaign(
    session: AsyncSession,
    bot: Any,
    campaign: ReferralCampaign,
    progress: Callable[[int, int], Awaitable[None]] | None = None,
    **recheck_kwargs: Any,
) -> dict[str, Any]:
    """Final re-check, then freeze the podium: one winner per prize, taking the top
    inviters still in every channel in leaderboard order. An inviter is held to the
    channels that were required when they joined the challenge (see `channels_for`)."""
    stats = await recheck_campaign(session, bot, campaign, progress=progress, **recheck_kwargs)
    if stats["aborted"]:
        return stats

    channels = active_channels(campaign)
    # Whoever was verified before this campaign had any channel did it for an earlier
    # campaign, so all of this one's channels apply to them
    opened = min((as_utc(c.created_at) for c in campaign.channels if c.created_at), default=None)
    places = prizes(campaign)
    podium: list[dict[str, Any]] = []
    try:
        for row in await leaderboard(session, campaign.id, limit=len(places) + 20):
            since = row.user.subscribed_verified_at
            if since is not None and opened is not None and as_utc(since) < opened:
                since = None
            ok, _ = await check_membership(bot, row.user.tg_id, channels_for(channels, since))
            if not ok:
                continue
            place = len(podium) + 1
            podium.append(
                {
                    "place": place,
                    "prize": places[place - 1],
                    "tg_user_id": row.user.id,
                    "tg_id": row.user.tg_id,
                    "username": row.user.username,
                    "first_name": row.user.first_name,
                    "last_name": row.user.last_name,
                    "invites": row.invites,
                }
            )
            if len(podium) == len(places):
                break
    except ChannelCheckError as e:
        stats["aborted"] = True
        stats["reason"] = f"Could not check a channel: {e.detail}"
        campaign.last_recheck_stats = dict(stats)
        return stats

    campaign.podium = podium
    campaign.winner_tg_user_id = podium[0]["tg_user_id"] if podium else None
    campaign.finalized_at = utcnow()
    stats["winner_tg_user_id"] = campaign.winner_tg_user_id
    campaign.last_recheck_stats = dict(stats)
    await session.flush()
    return stats


# ===== Admin views =====


def _participant_counts(campaign_id: int):
    invitee = aliased(TelegramUser)

    def _n(status: str):
        return func.sum(case((invitee.referral_status == status, 1), else_=0))

    return (
        select(
            invitee.referred_by_id.label("referrer_id"),
            _n(REFERRAL_COUNTED).label("counted"),
            _n(REFERRAL_PENDING).label("pending"),
            _n(REFERRAL_REVOKED).label("revoked"),
        )
        .where(invitee.campaign_id == campaign_id, invitee.referred_by_id.isnot(None))
        .group_by(invitee.referred_by_id)
        .subquery()
    )


def participants_query(campaign_id: int, search: str | None = None):
    """Users who joined during the campaign or invited someone in it, with invite counts."""
    counts = _participant_counts(campaign_id)
    counted = func.coalesce(counts.c.counted, 0)
    query = (
        select(
            TelegramUser,
            counted.label("counted"),
            func.coalesce(counts.c.pending, 0).label("pending"),
            func.coalesce(counts.c.revoked, 0).label("revoked"),
        )
        .options(selectinload(TelegramUser.referred_by))
        .outerjoin(counts, counts.c.referrer_id == TelegramUser.id)
        .where(or_(TelegramUser.campaign_id == campaign_id, counts.c.referrer_id.isnot(None)))
    )
    if search:
        term = f"%{search.strip().lstrip('@')}%"
        conditions: list[ColumnElement[bool]] = [
            TelegramUser.first_name.ilike(term),
            TelegramUser.last_name.ilike(term),
            TelegramUser.username.ilike(term),
        ]
        if search.strip().isdigit():
            conditions.append(TelegramUser.tg_id == int(search.strip()))
        query = query.where(or_(*conditions))
    return query.order_by(counted.desc(), TelegramUser.id.asc())


async def campaign_stats(session: AsyncSession, campaign: ReferralCampaign) -> dict[str, int]:
    def _count(*conditions):
        return (
            select(func.count())
            .select_from(TelegramUser)
            .where(TelegramUser.campaign_id == campaign.id, *conditions)
        )

    ranking = _ranking(campaign.id)
    return {
        "participants": await session.scalar(_count()) or 0,
        "subscribed": await session.scalar(_count(TelegramUser.subscribed_verified_at.isnot(None)))
        or 0,
        "pending": await session.scalar(_count(TelegramUser.referral_status == REFERRAL_PENDING))
        or 0,
        "counted": await session.scalar(_count(TelegramUser.referral_status == REFERRAL_COUNTED))
        or 0,
        "revoked": await session.scalar(_count(TelegramUser.referral_status == REFERRAL_REVOKED))
        or 0,
        "qualified": await session.scalar(
            select(func.count())
            .select_from(ranking)
            .where(ranking.c.invites >= campaign.required_invites)
        )
        or 0,
        "blocked": await session.scalar(_count(TelegramUser.is_blocked.is_(True))) or 0,
        "disqualified": await session.scalar(_count(TelegramUser.is_disqualified.is_(True))) or 0,
    }
