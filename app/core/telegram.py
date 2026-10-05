"""
Telegram Bot API client for the web process.

The web app only calls Bot API methods (member checks, invite links). Polling for
updates happens in the separate bot service (`python -m app.bot`); two pollers on
one token would fight over getUpdates.
"""

import asyncio
import logging

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.middlewares.base import (
    BaseRequestMiddleware,
    NextRequestMiddlewareType,
)
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import Response, TelegramMethod
from aiogram.methods.base import TelegramType

from app.core.config import settings

logger = logging.getLogger(__name__)

_bot: Bot | None = None


class TelegramNotConfiguredError(RuntimeError):
    pass


class RetryAfterMiddleware(BaseRequestMiddleware):
    """Wait out short flood limits (HTTP 429) instead of failing the request.

    aiogram doesn't retry on its own, and a burst of /starts right after the link is
    posted is exactly when Telegram starts answering 429. This is the only retry layer:
    callers treat a TelegramRetryAfter that gets through as a failed call.
    """

    def __init__(self, max_wait: float = 10, attempts: int = 3):
        self.max_wait = max_wait
        self.attempts = attempts

    async def __call__(
        self,
        make_request: NextRequestMiddlewareType[TelegramType],
        bot: Bot,
        method: TelegramMethod[TelegramType],
    ) -> Response[TelegramType]:
        for attempt in range(self.attempts):
            try:
                return await make_request(bot, method)
            except TelegramRetryAfter as e:
                if attempt == self.attempts - 1 or e.retry_after > self.max_wait:
                    raise
                logger.info("Flood wait %ss on %s", e.retry_after, type(method).__name__)
                await asyncio.sleep(e.retry_after + 0.5)
        raise AssertionError("unreachable")


def create_bot() -> Bot:
    if not settings.telegram_bot_token:
        raise TelegramNotConfiguredError("TELEGRAM_BOT_TOKEN is not set")
    bot = Bot(
        token=settings.telegram_bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True),
    )
    bot.session.middleware(RetryAfterMiddleware())
    return bot


def get_bot() -> Bot:
    global _bot
    if _bot is None:
        _bot = create_bot()
    return _bot


async def close_bot() -> None:
    global _bot
    if _bot is not None:
        await _bot.session.close()
        _bot = None


def bot_url() -> str | None:
    username = settings.telegram_bot_username.lstrip("@")
    return f"https://t.me/{username}" if username else None
