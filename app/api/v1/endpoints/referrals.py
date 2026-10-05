"""
Telegram referral campaign: the public invite leaderboard and campaign management.

The bot itself runs in a separate process (`python -m app.bot`). The web process only
calls the Bot API here: to check the bot's rights in channels, create the private-group
link, and run re-checks.
"""

import csv
import io
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Annotated

from aiogram.exceptions import TelegramAPIError
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import get_db
from app.core.deps import ReferralManager
from app.core.redis_client import get_redis
from app.core.spreadsheet import csv_safe
from app.core.telegram import TelegramNotConfiguredError, bot_url, get_bot
from app.models.referral import (
    REFERRAL_COUNTED,
    ReferralCampaign,
    ReferralChannel,
    TelegramUser,
)
from app.schemas.referral import (
    CampaignJobStatus,
    CampaignStatsResponse,
    ChannelAddRequest,
    ChannelCheckResult,
    ChatRefRequest,
    DisqualifyRequest,
    InviteeResponse,
    LeaderboardEntry,
    LeaderboardResponse,
    ParticipantListResponse,
    ParticipantResponse,
    PodiumEntry,
    PublicCampaign,
    ReferralCampaignCreate,
    ReferralCampaignResponse,
    ReferralCampaignUpdate,
    ReferralChannelResponse,
)
from app.services import referral_jobs
from app.services import referral_service as svc

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/referrals", tags=["Referrals"])

DbSession = Annotated[AsyncSession, Depends(get_db)]

LEADERBOARD_CACHE_TTL = 30
# A removed channel added back this soon is the same requirement (its title or link was
# being fixed); any later, it's a new one
CHANNEL_RESTORE_WINDOW = timedelta(minutes=15)

_TME_LINK = re.compile(
    r"^(?:https?://)?(?:t\.me|telegram\.me)/(?:s/)?([A-Za-z][A-Za-z0-9_]{3,31})/?$"
)
_USERNAME = re.compile(r"^@?([A-Za-z][A-Za-z0-9_]{3,31})$")
_CHAT_ID = re.compile(r"^-?\d{5,20}$")
_INVITE_LINK = re.compile(r"^(?:https?://)?(?:t\.me|telegram\.me)/(?:\+|joinchat/)\S+$")


def _bot():
    try:
        return get_bot()
    except TelegramNotConfiguredError:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "The Telegram bot isn't configured. Set TELEGRAM_BOT_TOKEN first.",
        ) from None


def _parse_chat_ref(raw: str) -> int | str:
    value = raw.strip()
    if _CHAT_ID.match(value):
        return int(value)
    match = _TME_LINK.match(value) or _USERNAME.match(value)
    if match:
        return f"@{match.group(1)}"
    if _INVITE_LINK.match(value):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Telegram doesn't let bots look up private invite links. Add the bot to the chat "
            "as an admin: it will message you the chat ID (or send /chatid in the group), "
            "then paste that ID here.",
        )
    raise HTTPException(
        status.HTTP_400_BAD_REQUEST,
        "Use a public @username, a t.me/username link, or the numeric chat id "
        "(private invite links like t.me/+abc can't be looked up).",
    )


async def _resolve_chat(bot, raw: str):
    try:
        return await bot.get_chat(_parse_chat_ref(raw))
    except TelegramAPIError as e:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"Telegram couldn't find that chat ({e.message}). Add the bot to it as an admin first.",
        ) from None


def _reject_basic_group(chat) -> None:
    """Telegram moves a basic group to a new chat id when it becomes a supergroup (which
    can happen on its own), and every stored reference to the old id then breaks."""
    if chat.type == "group":
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"{chat.title} is a basic group. Upgrade it to a supergroup first (for example, "
            "set 'Chat history for new members' to Visible), then add it again.",
        )


async def _campaign_or_404(db: AsyncSession, campaign_id: int) -> ReferralCampaign:
    campaign = await svc.get_campaign(db, campaign_id)
    if campaign is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Campaign not found")
    return campaign


async def _drop_leaderboard_cache() -> None:
    """Call after committing, or a request in between re-caches the old standings."""
    try:
        redis = get_redis()
        keys = [k async for k in redis.scan_iter("referral:leaderboard:*")]
        if keys:
            await redis.delete(*keys)
    except Exception:
        pass


# ===== Public =====


@router.get("/leaderboard", response_model=LeaderboardResponse)
async def public_leaderboard(db: DbSession, limit: int = Query(50, ge=1, le=100)):
    """Invite leaderboard for the running (or last finished) campaign. No login needed."""
    cache_key = f"referral:leaderboard:{limit}"
    try:
        cached = await get_redis().get(cache_key)
        if cached:
            return Response(content=cached, media_type="application/json")
    except Exception:
        pass

    now = datetime.now(UTC)
    campaign = await svc.get_public_campaign(db)
    result = LeaderboardResponse(bot_url=bot_url(), updated_at=now)
    if campaign is not None:
        rows = await svc.leaderboard(db, campaign.id, limit)
        result.campaign = PublicCampaign(
            id=campaign.id,
            title=campaign.title,
            prize_text=campaign.prize_text,
            prizes=svc.prizes(campaign),
            mock_date=svc.upcoming_mock_date(campaign, now),
            required_invites=campaign.required_invites,
            starts_at=campaign.starts_at,
            ends_at=campaign.ends_at,
            is_accepting=svc.is_accepting(campaign, now),
            finalized_at=campaign.finalized_at,
        )
        result.entries = [
            LeaderboardEntry(
                rank=row.rank,
                name=svc.mask_name(row.user.first_name, row.user.last_name),
                invites=row.invites,
            )
            for row in rows
        ]
        result.total_participants = (
            await db.scalar(
                select(func.count())
                .select_from(TelegramUser)
                .where(TelegramUser.campaign_id == campaign.id)
            )
            or 0
        )
        result.total_invites = (
            await db.scalar(
                select(func.count())
                .select_from(TelegramUser)
                .where(
                    TelegramUser.campaign_id == campaign.id,
                    TelegramUser.referral_status == REFERRAL_COUNTED,
                )
            )
            or 0
        )
        if campaign.finalized_at and campaign.winner_tg_user_id:
            winner = await db.get(TelegramUser, campaign.winner_tg_user_id)
            if winner is not None:
                rank, _ = await svc.rank_of(db, campaign.id, winner.id)
                result.winner = LeaderboardEntry(
                    rank=rank or 1,
                    name=svc.mask_name(winner.first_name, winner.last_name),
                    invites=await svc.invite_count(db, campaign.id, winner.id),
                )
        if campaign.finalized_at:
            result.winners = [
                PodiumEntry(
                    rank=p["place"],
                    name=svc.mask_name(p.get("first_name"), p.get("last_name")),
                    invites=p["invites"],
                    prize=p["prize"],
                )
                for p in campaign.podium or []
            ]

    body = result.model_dump_json()
    try:
        await get_redis().set(cache_key, body, ex=LEADERBOARD_CACHE_TTL)
    except Exception:
        pass
    return Response(content=body, media_type="application/json")


# ===== Admin: campaigns =====


@router.get("/admin/campaigns", response_model=list[ReferralCampaignResponse])
async def list_campaigns(db: DbSession, _: ReferralManager):
    result = await db.execute(
        select(ReferralCampaign)
        .options(selectinload(ReferralCampaign.channels), selectinload(ReferralCampaign.winner))
        .order_by(ReferralCampaign.id.desc())
    )
    return result.scalars().all()


@router.post(
    "/admin/campaigns",
    response_model=ReferralCampaignResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_campaign(data: ReferralCampaignCreate, db: DbSession, _: ReferralManager):
    campaign = ReferralCampaign(**data.model_dump(), is_active=False)
    db.add(campaign)
    await db.flush()
    return await _campaign_or_404(db, campaign.id)


@router.get("/admin/campaigns/{campaign_id}", response_model=ReferralCampaignResponse)
async def get_campaign(campaign_id: int, db: DbSession, _: ReferralManager):
    return await _campaign_or_404(db, campaign_id)


@router.patch("/admin/campaigns/{campaign_id}", response_model=ReferralCampaignResponse)
async def update_campaign(
    campaign_id: int, data: ReferralCampaignUpdate, db: DbSession, _: ReferralManager
):
    campaign = await _campaign_or_404(db, campaign_id)
    changes = data.model_dump(exclude_unset=True)
    if "title" in changes and not changes["title"]:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Title can't be empty")
    if "required_invites" in changes and changes["required_invites"] is None:
        del changes["required_invites"]
    for key, value in changes.items():
        setattr(campaign, key, value)
    if (
        campaign.starts_at
        and campaign.ends_at
        and svc.as_utc(campaign.ends_at) <= svc.as_utc(campaign.starts_at)
    ):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "ends_at must be after starts_at"
        )
    await db.commit()
    await _drop_leaderboard_cache()
    return campaign


@router.post("/admin/campaigns/{campaign_id}/activate", response_model=ReferralCampaignResponse)
async def activate_campaign(campaign_id: int, db: DbSession, _: ReferralManager):
    """Make this the running campaign. Only one campaign is active at a time."""
    campaign = await _campaign_or_404(db, campaign_id)
    if campaign.finalized_at:
        raise HTTPException(status.HTTP_409_CONFLICT, "A finalized campaign can't be reactivated")
    if not svc.active_channels(campaign):
        # With nothing to subscribe to, every invite would count the moment it's made
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Add at least one required channel before activating"
        )
    await db.execute(
        update(ReferralCampaign).where(ReferralCampaign.id != campaign.id).values(is_active=False)
    )
    campaign.is_active = True
    await db.commit()
    await _drop_leaderboard_cache()
    return campaign


@router.post("/admin/campaigns/{campaign_id}/deactivate", response_model=ReferralCampaignResponse)
async def deactivate_campaign(campaign_id: int, db: DbSession, _: ReferralManager):
    campaign = await _campaign_or_404(db, campaign_id)
    if campaign.finalized_at:
        # It stays active so the bot keeps showing the results and answering join requests
        raise HTTPException(status.HTTP_409_CONFLICT, "A finalized campaign stays active")
    campaign.is_active = False
    await db.commit()
    await _drop_leaderboard_cache()
    return campaign


# ===== Admin: channels and the private group =====


@router.post(
    "/admin/campaigns/{campaign_id}/channels",
    response_model=ReferralChannelResponse,
    status_code=status.HTTP_201_CREATED,
)
async def add_channel(campaign_id: int, data: ChannelAddRequest, db: DbSession, _: ReferralManager):
    """Add a required channel. The bot must already be an admin there."""
    campaign = await _campaign_or_404(db, campaign_id)
    bot = _bot()
    chat = await _resolve_chat(bot, data.chat)
    _reject_basic_group(chat)
    if chat.type not in ("channel", "supergroup"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "That's not a channel or group")
    ok, detail = await svc.bot_admin_status(bot, chat.id)
    if not ok:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"{chat.title}: {detail}. Make the bot an admin there, then try again.",
        )
    existing = await db.scalar(
        select(ReferralChannel).where(
            ReferralChannel.campaign_id == campaign.id, ReferralChannel.chat_id == chat.id
        )
    )
    if existing is not None and existing.is_active:
        raise HTTPException(status.HTTP_409_CONFLICT, "This channel is already on the list")

    join_url = (data.join_url or "").strip()
    if not join_url and chat.username:
        join_url = f"https://t.me/{chat.username}"
    if not join_url:
        try:
            link = await bot.create_chat_invite_link(chat.id, name="SAT VALLEY referral gate")
            join_url = link.invite_link
        except TelegramAPIError as e:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"This channel is private and the bot couldn't create a join link ({e.message}). "
                "Paste a join link instead.",
            ) from None

    fields = {
        "username": chat.username,
        "title": (data.title or chat.title or chat.username or str(chat.id))[:255],
        "join_url": join_url[:255],
        "sort_order": max((c.sort_order for c in campaign.channels), default=-1) + 1,
        "is_active": True,
    }
    if existing is not None:
        # Removed earlier (its updated_at is when). Back within the window, it keeps its
        # original created_at, so the invites that counted while it was required are still
        # held to it; later, it binds only what comes next (see `svc.channels_for`)
        if svc.utcnow() - svc.as_utc(existing.updated_at) > CHANNEL_RESTORE_WINDOW:
            existing.created_at = svc.utcnow()
        for key, value in fields.items():
            setattr(existing, key, value)
        channel = existing
    else:
        channel = ReferralChannel(campaign_id=campaign.id, chat_id=chat.id, **fields)
        campaign.channels.append(channel)
    await db.flush()
    return channel


@router.delete("/admin/channels/{channel_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_channel(channel_id: int, db: DbSession, _: ReferralManager):
    channel = await db.get(ReferralChannel, channel_id)
    if channel is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Channel not found")
    campaign = await _campaign_or_404(db, channel.campaign_id)
    if (
        campaign.is_active
        and campaign.finalized_at is None
        and channel.is_active
        and len(svc.active_channels(campaign)) == 1
    ):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "A running campaign needs at least one channel. Add the new one first, "
            "or deactivate the campaign.",
        )
    if campaign.finalized_at is None:
        # Kept as an inactive row: adding it back soon (how a channel is edited) restores
        # it instead of freeing every invite made before (see add_channel)
        channel.is_active = False
    else:
        await db.delete(channel)
    await db.flush()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/admin/campaigns/{campaign_id}/channels/check",
    response_model=list[ChannelCheckResult],
)
async def check_channels(campaign_id: int, db: DbSession, _: ReferralManager):
    """Is the bot still an admin in every required channel (and the private group)?"""
    campaign = await _campaign_or_404(db, campaign_id)
    bot = _bot()
    results = []
    for channel in svc.active_channels(campaign):
        ok, detail = await svc.bot_admin_status(bot, channel.chat_id)
        results.append(
            ChannelCheckResult(
                channel_id=channel.id,
                chat_id=channel.chat_id,
                title=channel.title,
                ok=ok,
                detail=detail,
            )
        )
    if campaign.private_group_chat_id is not None:
        # Without invite rights the bot can't approve join requests to the group
        ok, detail = await svc.bot_admin_status(
            bot, campaign.private_group_chat_id, need_invite_rights=True
        )
        results.append(
            ChannelCheckResult(
                kind="group",
                chat_id=campaign.private_group_chat_id,
                title="Private group",
                ok=ok,
                detail=detail,
            )
        )
    return results


@router.post("/admin/campaigns/{campaign_id}/group", response_model=ReferralCampaignResponse)
async def set_private_group(
    campaign_id: int, data: ChatRefRequest, db: DbSession, _: ReferralManager
):
    """Set the private group and create its join-request link.

    Requests through the link are approved by the bot only for qualified users, so a
    forwarded link is useless on its own.
    """
    campaign = await _campaign_or_404(db, campaign_id)
    bot = _bot()
    chat = await _resolve_chat(bot, data.chat)
    _reject_basic_group(chat)
    if chat.type != "supergroup":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The private chat must be a group")
    ok, detail = await svc.bot_admin_status(bot, chat.id, need_invite_rights=True)
    if not ok:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"{chat.title}: {detail}")
    try:
        link = await bot.create_chat_invite_link(
            chat.id, name="SAT VALLEY qualified", creates_join_request=True
        )
    except TelegramAPIError as e:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"Couldn't create the group link: {e.message}"
        ) from None

    campaign.private_group_chat_id = chat.id
    campaign.private_group_invite_link = link.invite_link
    await db.flush()
    return campaign


# ===== Admin: participants =====


def _participant(user: TelegramUser, counted: int, pending: int, revoked: int, required: int):
    return ParticipantResponse(
        id=user.id,
        tg_id=user.tg_id,
        username=user.username,
        first_name=user.first_name,
        last_name=user.last_name,
        counted=counted,
        pending=pending,
        revoked=revoked,
        is_qualified=counted >= required and not user.is_disqualified,
        is_disqualified=user.is_disqualified,
        disqualified_reason=user.disqualified_reason,
        is_blocked=user.is_blocked,
        subscribed_verified_at=user.subscribed_verified_at,
        group_access_granted_at=user.group_access_granted_at,
        group_joined_at=user.group_joined_at,
        referred_by_name=user.referred_by.full_name if user.referred_by else None,
        created_at=user.created_at,
    )


@router.get("/admin/campaigns/{campaign_id}/participants", response_model=ParticipantListResponse)
async def list_participants(
    campaign_id: int,
    db: DbSession,
    _: ReferralManager,
    search: str | None = Query(None, max_length=100),
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
):
    campaign = await _campaign_or_404(db, campaign_id)
    query = svc.participants_query(campaign.id, search)
    total = await db.scalar(select(func.count()).select_from(query.order_by(None).subquery()))
    rows = await db.execute(query.offset((page - 1) * page_size).limit(page_size))
    return ParticipantListResponse(
        items=[
            _participant(user, counted, pending, revoked, campaign.required_invites)
            for user, counted, pending, revoked in rows.all()
        ],
        total=total or 0,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/admin/campaigns/{campaign_id}/participants/{participant_id}/invitees",
    response_model=list[InviteeResponse],
)
async def list_invitees(campaign_id: int, participant_id: int, db: DbSession, _: ReferralManager):
    result = await db.scalars(
        select(TelegramUser)
        .where(
            TelegramUser.campaign_id == campaign_id,
            TelegramUser.referred_by_id == participant_id,
        )
        .order_by(TelegramUser.created_at.desc(), TelegramUser.id.desc())
    )
    return result.all()


async def _telegram_user_or_404(db: AsyncSession, participant_id: int) -> TelegramUser:
    user = await db.get(TelegramUser, participant_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Participant not found")
    return user


@router.post(
    "/admin/participants/{participant_id}/disqualify", status_code=status.HTTP_204_NO_CONTENT
)
async def disqualify(
    participant_id: int, data: DisqualifyRequest, db: DbSession, _: ReferralManager
):
    """Remove someone from the leaderboard (e.g. fake accounts). Their invites stay recorded."""
    user = await _telegram_user_or_404(db, participant_id)
    user.is_disqualified = True
    user.disqualified_reason = data.reason
    await db.commit()
    await _drop_leaderboard_cache()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/admin/participants/{participant_id}/requalify", status_code=status.HTTP_204_NO_CONTENT
)
async def requalify(participant_id: int, db: DbSession, _: ReferralManager):
    user = await _telegram_user_or_404(db, participant_id)
    user.is_disqualified = False
    user.disqualified_reason = None
    await db.commit()
    await _drop_leaderboard_cache()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ===== Admin: re-check, finalize, stats, export =====


async def _job_status(campaign: ReferralCampaign) -> CampaignJobStatus:
    state = await referral_jobs.get_state(campaign.id)
    return CampaignJobStatus(
        running=bool(state.get("running")),
        kind=state.get("kind"),
        checked=state.get("checked", 0),
        total=state.get("total", 0),
        error=state.get("error"),
        last_recheck_at=campaign.last_recheck_at,
        last_recheck_stats=campaign.last_recheck_stats,
        finalized_at=campaign.finalized_at,
    )


async def _start_job(db: AsyncSession, campaign_id: int, kind: str) -> CampaignJobStatus:
    campaign = await _campaign_or_404(db, campaign_id)
    if campaign.finalized_at:
        # Results are frozen; a re-check now could only move the published standings
        raise HTTPException(status.HTTP_409_CONFLICT, "This campaign is already finalized")
    bot = _bot()
    # The job opens its own session; make sure it can see everything saved so far
    await db.commit()
    if not await referral_jobs.start_job(
        campaign.id, kind, bot, on_done=lambda _: _drop_leaderboard_cache()
    ):
        raise HTTPException(status.HTTP_409_CONFLICT, "A re-check or finalize is already running")
    return await _job_status(campaign)


@router.post(
    "/admin/campaigns/{campaign_id}/recheck",
    response_model=CampaignJobStatus,
    status_code=status.HTTP_202_ACCEPTED,
)
async def start_recheck(campaign_id: int, db: DbSession, _: ReferralManager):
    """Re-verify every counted invite in the background and revoke those who left."""
    return await _start_job(db, campaign_id, "recheck")


@router.post(
    "/admin/campaigns/{campaign_id}/finalize",
    response_model=CampaignJobStatus,
    status_code=status.HTTP_202_ACCEPTED,
)
async def start_finalize(campaign_id: int, db: DbSession, _: ReferralManager):
    """Final re-check, then freeze the winner. Can't be undone."""
    return await _start_job(db, campaign_id, "finalize")


@router.get("/admin/campaigns/{campaign_id}/job", response_model=CampaignJobStatus)
async def job_status(campaign_id: int, db: DbSession, _: ReferralManager):
    return await _job_status(await _campaign_or_404(db, campaign_id))


@router.get("/admin/campaigns/{campaign_id}/stats", response_model=CampaignStatsResponse)
async def campaign_stats(campaign_id: int, db: DbSession, _: ReferralManager):
    campaign = await _campaign_or_404(db, campaign_id)
    return CampaignStatsResponse(**await svc.campaign_stats(db, campaign))


@router.get("/admin/campaigns/{campaign_id}/export.csv")
async def export_participants(campaign_id: int, db: DbSession, _: ReferralManager):
    campaign = await _campaign_or_404(db, campaign_id)
    ranks = {row.user.id: row.rank for row in await svc.leaderboard(db, campaign.id, limit=None)}
    rows = await db.execute(svc.participants_query(campaign.id))

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "rank",
            "telegram_id",
            "username",
            "first_name",
            "last_name",
            "counted",
            "pending",
            "revoked",
            "qualified",
            "disqualified",
            "disqualified_reason",
            "blocked_bot",
            "subscribed_at",
            "group_joined_at",
            "invited_by",
            "joined_at",
        ]
    )
    for user, counted, pending, revoked in rows.all():
        writer.writerow(
            [
                ranks.get(user.id, ""),
                user.tg_id,
                csv_safe(user.username),
                csv_safe(user.first_name),
                csv_safe(user.last_name),
                counted,
                pending,
                revoked,
                "yes" if counted >= campaign.required_invites and not user.is_disqualified else "",
                "yes" if user.is_disqualified else "",
                csv_safe(user.disqualified_reason),
                "yes" if user.is_blocked else "",
                user.subscribed_verified_at.isoformat() if user.subscribed_verified_at else "",
                user.group_joined_at.isoformat() if user.group_joined_at else "",
                csv_safe(user.referred_by.full_name if user.referred_by else ""),
                user.created_at.isoformat() if user.created_at else "",
            ]
        )

    return Response(
        content="﻿" + buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="referrals-campaign-{campaign.id}.csv"'
        },
    )
