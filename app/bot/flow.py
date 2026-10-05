"""Steps shared by the handlers: the subscription gate, onboarding and the referral card."""

import logging
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import FSInputFile, InlineKeyboardMarkup, Message
from aiogram.types import User as AiogramUser
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import keyboards, texts
from app.models.referral import ReferralCampaign, TelegramUser
from app.services import referral_service as svc

logger = logging.getLogger(__name__)

PHOTO_PATH = Path(__file__).parent / "assets" / "teacher.jpg"


def profile_of(user: AiogramUser) -> svc.TgProfile:
    return svc.TgProfile(
        tg_id=user.id,
        username=user.username,
        first_name=user.first_name,
        last_name=user.last_name,
        language_code=user.language_code,
    )


def not_running_text(campaign: ReferralCampaign | None) -> str | None:
    """Text to show instead of the challenge when there's nothing to take part in yet."""
    if campaign is None:
        return texts.no_campaign()
    if campaign.starts_at and svc.utcnow() < svc.as_utc(campaign.starts_at):
        return texts.not_started(campaign)
    return None


async def send_card(
    bot: Bot,
    chat_id: int,
    session: AsyncSession,
    campaign: ReferralCampaign,
    user: TelegramUser,
    bot_username: str,
) -> None:
    """The referral card: a post for friends (teacher photo, what the mock gives, the prizes,
    the personal link and a join button) that the user forwards as it is, then a private
    note under it with their progress and a share button."""
    link = texts.invite_link(bot_username, user.ref_code)
    count = await svc.invite_count(session, campaign.id, user.id)
    await _send_post(bot, chat_id, campaign, texts.card(campaign, link), keyboards.invite(link))
    note = texts.card_note(campaign, count)
    try:
        await bot.send_message(
            chat_id, note, reply_markup=keyboards.share(link, texts.share_text(campaign))
        )
    except TelegramBadRequest as e:
        # Telegram caps a button's URL, which carries the whole share text
        logger.warning("Full share text refused, sending the short one: %s", e)
        await bot.send_message(
            chat_id, note, reply_markup=keyboards.share(link, texts.share_text_short(campaign))
        )


async def _send_post(
    bot: Bot,
    chat_id: int,
    campaign: ReferralCampaign,
    caption: str,
    markup: InlineKeyboardMarkup,
) -> None:
    """The teacher photo with `caption`, by its cached file id when there is one."""
    if texts.visible_length(caption) > texts.CAPTION_LIMIT:
        # A long prize text set by an admin; a text message holds up to 4096
        await bot.send_message(chat_id, caption, reply_markup=markup)
        return
    if campaign.photo_file_id:
        try:
            await bot.send_photo(
                chat_id, campaign.photo_file_id, caption=caption, reply_markup=markup
            )
            return
        except TelegramBadRequest:
            campaign.photo_file_id = None
    if PHOTO_PATH.exists():
        sent = await bot.send_photo(
            chat_id, FSInputFile(PHOTO_PATH), caption=caption, reply_markup=markup
        )
        if sent.photo:
            campaign.photo_file_id = sent.photo[-1].file_id
        return
    await bot.send_message(chat_id, caption, reply_markup=markup)


async def onboard(
    bot: Bot,
    chat_id: int,
    session: AsyncSession,
    campaign: ReferralCampaign,
    user: TelegramUser,
    bot_username: str,
) -> None:
    await bot.send_message(chat_id, texts.rules(campaign), reply_markup=keyboards.menu())
    await send_card(bot, chat_id, session, campaign, user, bot_username)


async def verify_subscription(
    bot: Bot,
    message: Message,
    session: AsyncSession,
    campaign: ReferralCampaign,
    user: TelegramUser,
    outbox: list[svc.Notice],
) -> bool:
    """Live check of every channel. Shows the gate and returns False if any is missing."""
    channels = svc.active_channels(campaign)
    if not channels:
        # Would count every invite unchecked; the admin page refuses to run like this
        logger.error("Campaign %s is running with no required channels", campaign.id)
        await message.answer(texts.check_unavailable())
        return False
    try:
        ok, missing = await svc.check_membership(bot, user.tg_id, channels)
    except svc.ChannelCheckError as e:
        logger.error("Subscription check failed: %s", e)
        await message.answer(texts.check_unavailable())
        return False
    if not ok:
        await message.answer(texts.gate(), reply_markup=keyboards.gate(missing))
        return False
    outbox.extend(await svc.confirm_subscription(session, user, campaign))
    # Saved before the replies, so a failed send can't undo the invite
    await session.commit()
    return True


async def ready_user(
    bot: Bot, message: Message, session: AsyncSession, outbox: list[svc.Notice]
) -> tuple[ReferralCampaign, TelegramUser] | None:
    """For menu actions: the campaign and a subscribed user, or None after replying why not."""
    campaign = await svc.get_active_campaign(session)
    blocker = not_running_text(campaign)
    if blocker:
        await message.answer(blocker)
        return None
    assert campaign is not None

    user = await svc.get_tg_user(session, message.from_user.id)
    if user is None:
        user, _ = await svc.register_start(session, profile_of(message.from_user), None, campaign)
        await session.commit()
    if user.is_disqualified:
        await message.answer(texts.blocked_from_challenge())
        return None
    if user.subscribed_verified_at is None and not await verify_subscription(
        bot, message, session, campaign, user, outbox
    ):
        return None
    return campaign, user
