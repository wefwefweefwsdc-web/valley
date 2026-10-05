"""/stats and /recheck for the Telegram ids in TELEGRAM_ADMIN_IDS."""

from typing import Any

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import texts
from app.core.config import settings
from app.services import referral_jobs
from app.services import referral_service as svc

router = Router(name="admin")
router.message.filter(
    F.chat.type == ChatType.PRIVATE,
    F.from_user.id.in_(set(settings.telegram_admin_ids_list)),
)


@router.message(Command("stats"))
async def stats(message: Message, session: AsyncSession) -> None:
    campaign = await svc.get_active_campaign(session)
    if campaign is None:
        await message.answer(texts.admin_no_campaign())
        return
    await message.answer(texts.admin_stats(campaign, await svc.campaign_stats(session, campaign)))


@router.message(Command("recheck"))
async def recheck(message: Message, bot: Bot, session: AsyncSession) -> None:
    campaign = await svc.get_active_campaign(session)
    if campaign is None:
        await message.answer(texts.admin_no_campaign())
        return
    if campaign.finalized_at is not None:
        await message.answer(texts.admin_finalized())
        return
    chat_id = message.chat.id

    async def report(result: dict[str, Any]) -> None:
        if result.get("aborted"):
            text = texts.admin_recheck_aborted(str(result.get("reason")))
        else:
            text = texts.admin_recheck_done(result["checked"], result["kept"], result["revoked"])
        await bot.send_message(chat_id, text)

    if await referral_jobs.start_job(campaign.id, "recheck", bot, on_done=report):
        await message.answer(texts.admin_recheck_started())
    else:
        await message.answer(texts.admin_job_running())
