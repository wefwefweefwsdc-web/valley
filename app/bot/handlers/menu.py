"""Menu actions: my link, my progress, leaderboard, rules, the SAT ustama explainer."""

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import flow, keyboards, texts
from app.core.config import settings
from app.models.referral import REFERRAL_COUNTED, REFERRAL_PENDING
from app.services import referral_service as svc

router = Router(name="menu")
router.message.filter(F.chat.type == ChatType.PRIVATE)


@router.message(Command("link"))
@router.message(F.text == texts.BTN_LINK)
async def my_link(
    message: Message, bot: Bot, session: AsyncSession, outbox: list[svc.Notice], bot_username: str
) -> None:
    ready = await flow.ready_user(bot, message, session, outbox)
    if not ready:
        return
    campaign, user = ready
    if not svc.is_accepting(campaign):
        # New invites can't count any more, so don't hand out a link to share
        await message.answer(texts.closed(campaign))
        return
    await flow.send_card(bot, message.chat.id, session, campaign, user, bot_username)


@router.message(Command("progress"))
@router.message(F.text == texts.BTN_PROGRESS)
async def my_progress(
    message: Message, bot: Bot, session: AsyncSession, outbox: list[svc.Notice]
) -> None:
    ready = await flow.ready_user(bot, message, session, outbox)
    if not ready:
        return
    campaign, user = ready
    counts = await svc.invite_counts(session, campaign.id, user.id)
    counted = counts[REFERRAL_COUNTED]
    rank, ranked = await svc.rank_of(session, campaign.id, user.id)

    markup = None
    if counted >= campaign.required_invites and campaign.private_group_invite_link:
        # Covers people who qualified before the group link was set up
        if user.group_access_granted_at is None:
            user.group_access_granted_at = svc.utcnow()
        markup = keyboards.group(campaign.private_group_invite_link)

    await message.answer(
        texts.progress(
            campaign,
            counted,
            counts[REFERRAL_PENDING],
            rank,
            ranked,
            unlocked=markup is not None,
        ),
        reply_markup=markup,
    )


@router.message(Command("top"))
@router.message(F.text == texts.BTN_TOP)
async def top(message: Message, bot: Bot, session: AsyncSession, outbox: list[svc.Notice]) -> None:
    ready = await flow.ready_user(bot, message, session, outbox)
    if not ready:
        return
    campaign, user = ready
    rows = [
        (row.rank, svc.mask_name(row.user.first_name, row.user.last_name), row.invites)
        for row in await svc.leaderboard(session, campaign.id, limit=10)
    ]
    rank, _ = await svc.rank_of(session, campaign.id, user.id)
    mine = await svc.invite_count(session, campaign.id, user.id)
    web_url = f"{settings.frontend_url.rstrip('/')}/reyting"
    await message.answer(
        texts.leaderboard(campaign, rows, (rank, mine)),
        reply_markup=keyboards.web_leaderboard(web_url),
    )


@router.message(Command("rules"))
@router.message(F.text == texts.BTN_RULES)
async def rules(message: Message, session: AsyncSession) -> None:
    campaign = await svc.get_active_campaign(session)
    blocker = flow.not_running_text(campaign)
    if blocker:
        await message.answer(blocker)
        return
    assert campaign is not None
    await message.answer(texts.rules(campaign))


@router.message(Command("ustama"))
@router.message(F.text == texts.BTN_USTAMA)
async def ustama(message: Message) -> None:
    # Open to everyone, even before the channel check or between campaigns: it's what
    # brings teachers to the bot
    await message.answer(texts.USTAMA_INFO, reply_markup=keyboards.menu())


@router.message()
async def fallback(
    message: Message, bot: Bot, session: AsyncSession, outbox: list[svc.Notice]
) -> None:
    ready = await flow.ready_user(bot, message, session, outbox)
    if ready:
        await message.answer(texts.use_menu(), reply_markup=keyboards.menu())
