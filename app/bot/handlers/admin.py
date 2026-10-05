"""/stats and /recheck for the Telegram ids in TELEGRAM_ADMIN_IDS."""

from html import escape
from typing import Any

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession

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
        await message.answer("No active campaign.")
        return
    s = await svc.campaign_stats(session, campaign)
    lines = [
        f"<b>{escape(campaign.title)}</b>",
        "",
        f"Participants: {s['participants']}",
        f"Subscribed: {s['subscribed']}",
        f"Invites counted: {s['counted']} · pending {s['pending']} · revoked {s['revoked']}",
        f"Qualified ({campaign.required_invites}+): {s['qualified']}",
        f"Blocked the bot: {s['blocked']} · disqualified {s['disqualified']}",
    ]
    if campaign.last_recheck_at:
        lines.append(f"Last re-check: {campaign.last_recheck_at:%d %b %H:%M} UTC")
    await message.answer("\n".join(lines))


@router.message(Command("recheck"))
async def recheck(message: Message, bot: Bot, session: AsyncSession) -> None:
    campaign = await svc.get_active_campaign(session)
    if campaign is None:
        await message.answer("No active campaign.")
        return
    if campaign.finalized_at is not None:
        await message.answer("This campaign is finalized, so its results are frozen.")
        return
    chat_id = message.chat.id

    async def report(result: dict[str, Any]) -> None:
        if result.get("aborted"):
            text = f"Re-check aborted, nothing changed.\n{escape(str(result.get('reason')))}"
        else:
            text = (
                f"Re-check done: {result['checked']} checked, "
                f"{result['kept']} kept, {result['revoked']} revoked."
            )
        await bot.send_message(chat_id, text)

    if await referral_jobs.start_job(campaign.id, "recheck", bot, on_done=report):
        await message.answer("Re-check started. I'll message you when it's done.")
    else:
        await message.answer("A re-check or finalize is already running.")
