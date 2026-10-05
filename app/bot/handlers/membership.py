"""Channel joins/leaves, private-group join requests, and users blocking the bot."""

import asyncio
import logging
from contextlib import suppress

from aiogram import Bot, F, Router
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.types import ChatJoinRequest, ChatMemberUpdated
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import texts
from app.bot.notify import send_notices
from app.core.database import async_session_maker
from app.services import referral_service as svc

logger = logging.getLogger(__name__)

router = Router(name="membership")

# A rejoin whose channel check failed (Telegram error, long flood wait) is retried once
# after this long. Nothing else would restore the invite: re-checks only revoke.
JOIN_RETRY_DELAY = 60.0
_retries: set[asyncio.Task] = set()


async def retry_join(bot: Bot, tg_id: int, delay: float = JOIN_RETRY_DELAY) -> None:
    await asyncio.sleep(delay)
    async with async_session_maker() as session:
        campaign = await svc.get_active_campaign(session)
        try:
            notices = await svc.handle_member_joined(session, bot, campaign, tg_id)
        except svc.ChannelCheckError as e:
            logger.warning("Re-check of %s after a join failed again: %s", tg_id, e)
            return
        await session.commit()
        await send_notices(bot, session, notices)


def schedule_join_retry(bot: Bot, tg_id: int) -> None:
    task = asyncio.create_task(retry_join(bot, tg_id))
    _retries.add(task)  # a reference, so the task isn't garbage-collected mid-way
    task.add_done_callback(_retries.discard)


@router.my_chat_member(F.chat.type == ChatType.PRIVATE)
async def on_bot_blocked(event: ChatMemberUpdated, session: AsyncSession) -> None:
    user = await svc.get_tg_user(session, event.from_user.id)
    if user:
        user.is_blocked = event.new_chat_member.status == ChatMemberStatus.KICKED


@router.chat_member()
async def on_chat_member(
    event: ChatMemberUpdated, bot: Bot, session: AsyncSession, outbox: list[svc.Notice]
) -> None:
    campaign = await svc.get_active_campaign(session)
    if campaign is None:
        return
    tg_id = event.new_chat_member.user.id
    was_in = svc.is_member_status(event.old_chat_member)
    is_in = svc.is_member_status(event.new_chat_member)

    if event.chat.id == campaign.private_group_chat_id:
        if is_in:
            user = await svc.get_tg_user(session, tg_id)
            if user and user.group_joined_at is None:
                user.group_joined_at = svc.utcnow()
        return

    if event.chat.id not in {c.chat_id for c in svc.active_channels(campaign)}:
        return
    if was_in and not is_in:
        try:
            outbox.extend(await svc.handle_member_left(session, bot, campaign, tg_id))
        except TelegramAPIError as e:
            logger.warning("Could not handle %s leaving: %s", tg_id, e)
    elif is_in and not was_in:
        try:
            outbox.extend(await svc.handle_member_joined(session, bot, campaign, tg_id))
        except svc.ChannelCheckError as e:
            logger.warning("Could not re-check %s after a join, retrying later: %s", tg_id, e)
            schedule_join_retry(bot, tg_id)


@router.chat_join_request()
async def on_join_request(req: ChatJoinRequest, bot: Bot, session: AsyncSession) -> None:
    campaign = await svc.get_group_campaign(session, req.chat.id)
    if campaign is None:
        return

    required = campaign.required_invites
    user = await svc.get_tg_user(session, req.from_user.id)
    counted = await svc.invite_count(session, campaign.id, user.id) if user else 0
    subscribed: bool | None = None  # None: not checked, the invites fall short
    missing: list = []
    if user and not user.is_disqualified and counted >= required:
        try:
            subscribed, missing = await svc.check_membership(
                bot, user.tg_id, svc.active_channels(campaign)
            )
        except svc.ChannelCheckError as e:
            # Leave the request pending for an admin rather than wrongly declining it
            logger.warning("Join request from %s left pending: %s", req.from_user.id, e)
            return

    if user and not user.is_disqualified and subscribed:
        await req.approve()
        now = svc.utcnow()
        user.group_access_granted_at = user.group_access_granted_at or now
        user.group_joined_at = user.group_joined_at or now
        with suppress(TelegramAPIError):
            await bot.send_message(req.user_chat_id, texts.join_approved())
        return

    if user and user.is_disqualified:
        reply = texts.blocked_from_challenge()
    else:
        reply = texts.join_declined(
            counted, required, subscribed, known=user is not None, missing=missing
        )
    # Before declining: someone who never started the bot can only be messaged through
    # user_chat_id while the request is still pending
    with suppress(TelegramAPIError):
        await bot.send_message(req.user_chat_id, reply)
    await req.decline()
