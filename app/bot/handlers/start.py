"""/start (with or without a referral payload) and the "I've subscribed" button."""

import logging
from contextlib import suppress

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandObject, CommandStart
from aiogram.types import CallbackQuery, Message, ReplyKeyboardRemove
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import flow, keyboards, texts
from app.services import referral_service as svc

logger = logging.getLogger(__name__)

router = Router(name="start")
router.message.filter(F.chat.type == ChatType.PRIVATE)

# Gate messages whose "I've subscribed" press is being handled, so a second tap while the
# first is still checking doesn't send the rules and the card twice (single replica)
_checking: set[tuple[int, int]] = set()


async def answer(cb: CallbackQuery, text: str | None = None, alert: bool = False) -> bool:
    """Answer the button press. Telegram only accepts that for a short while; a slow check
    (many channels, flood waits) makes it fail, and that must not stop the handler."""
    try:
        await cb.answer(text, show_alert=alert)
        return True
    except TelegramBadRequest:
        return False


@router.message(CommandStart())
async def cmd_start(
    message: Message,
    command: CommandObject,
    bot: Bot,
    session: AsyncSession,
    outbox: list[svc.Notice],
    bot_username: str,
) -> None:
    campaign = await svc.get_active_campaign(session)
    user, _ = await svc.register_start(
        session, flow.profile_of(message.from_user), command.args, campaign
    )
    # Saved before any reply: if a send fails later, the referral must survive
    await session.commit()

    blocker = flow.not_running_text(campaign)
    if blocker:
        await message.answer(blocker, reply_markup=ReplyKeyboardRemove())
        return
    assert campaign is not None
    if user.is_disqualified:
        await message.answer(texts.blocked_from_challenge())
        return

    await message.answer(texts.welcome(campaign))
    if not svc.is_accepting(campaign):
        await message.answer(texts.closed(campaign), reply_markup=keyboards.menu())
        return
    if await flow.verify_subscription(bot, message, session, campaign, user, outbox):
        await flow.onboard(bot, message.chat.id, session, campaign, user, bot_username)


@router.callback_query(F.data == keyboards.CHECK_SUBSCRIPTION)
async def on_check_subscription(
    cb: CallbackQuery,
    bot: Bot,
    session: AsyncSession,
    outbox: list[svc.Notice],
    bot_username: str,
) -> None:
    if not isinstance(cb.message, Message):
        await answer(cb)
        return
    key = (cb.message.chat.id, cb.message.message_id)
    if key in _checking:
        await answer(cb)
        return
    _checking.add(key)
    try:
        await _check_subscription(cb, cb.message, bot, session, outbox, bot_username)
    finally:
        _checking.discard(key)


async def _check_subscription(
    cb: CallbackQuery,
    message: Message,
    bot: Bot,
    session: AsyncSession,
    outbox: list[svc.Notice],
    bot_username: str,
) -> None:
    async def reply(text: str) -> None:
        # As an alert if the press can still be answered, else as a message
        if not await answer(cb, text, alert=True):
            await message.answer(text)

    campaign = await svc.get_active_campaign(session)
    blocker = flow.not_running_text(campaign)
    if blocker:
        await answer(cb)
        await message.answer(blocker)
        return
    assert campaign is not None

    user = await svc.get_tg_user(session, cb.from_user.id)
    if user is None:
        user, _ = await svc.register_start(session, flow.profile_of(cb.from_user), None, campaign)
        await session.commit()
    if user.is_disqualified:
        await reply(texts.blocked_from_challenge())
        return

    channels = svc.active_channels(campaign)
    if not channels:
        logger.error("Campaign %s is running with no required channels", campaign.id)
        await reply(texts.check_unavailable())
        return
    try:
        ok, missing = await svc.check_membership(bot, user.tg_id, channels)
    except svc.ChannelCheckError as e:
        logger.error("Subscription check failed: %s", e)
        await reply(texts.check_unavailable())
        return
    if not ok:
        # The refreshed gate lists what's missing even if the alert can't be shown
        await answer(cb, texts.still_missing(missing), alert=True)
        with suppress(TelegramBadRequest):
            await message.edit_reply_markup(reply_markup=keyboards.gate(missing))
        return

    await answer(cb, "Subscription confirmed ✓")
    outbox.extend(await svc.confirm_subscription(session, user, campaign))
    await session.commit()
    with suppress(TelegramBadRequest):
        await message.delete()

    if not svc.is_accepting(campaign):
        await message.answer(texts.closed(campaign), reply_markup=keyboards.menu())
        return
    await flow.onboard(bot, message.chat.id, session, campaign, user, bot_username)
