"""Turn service Notices into Telegram messages and send them."""

import asyncio
import logging

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.types import InlineKeyboardMarkup, ReplyKeyboardMarkup
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import keyboards, texts
from app.models.referral import TelegramUser
from app.services.referral_service import Notice

logger = logging.getLogger(__name__)


def render(notice: Notice) -> tuple[str, InlineKeyboardMarkup | ReplyKeyboardMarkup | None]:
    p = notice.params
    if notice.kind == "invite_counted":
        return texts.invite_counted(
            p["name"], p["count"], p["required"], p.get("restored", False)
        ), None
    if notice.kind == "qualified":
        return texts.qualified(p["count"]), keyboards.group(p["link"])
    if notice.kind == "invite_revoked":
        return texts.invite_revoked(p["name"], p["count"], p["required"]), None
    if notice.kind == "subscription_confirmed":
        return texts.subscription_confirmed(), keyboards.menu()
    raise ValueError(f"Unknown notice kind: {notice.kind}")


async def send_notices(bot: Bot, session: AsyncSession, notices: list[Notice]) -> None:
    """Send after the triggering change is committed. Marks users who blocked the bot."""
    blocked: set[int] = set()
    for notice in notices:
        if notice.tg_id in blocked:
            continue
        text, markup = render(notice)
        try:
            # Short flood waits are retried by the Bot's request middleware
            await bot.send_message(notice.tg_id, text, reply_markup=markup)
        except TelegramForbiddenError:
            blocked.add(notice.tg_id)
        except TelegramAPIError as e:
            logger.warning("Could not notify %s: %s", notice.tg_id, e.message)
        await asyncio.sleep(0.04)

    if blocked:
        await session.execute(
            update(TelegramUser).where(TelegramUser.tg_id.in_(blocked)).values(is_blocked=True)
        )
        await session.commit()
