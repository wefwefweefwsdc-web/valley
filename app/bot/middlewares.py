import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Any

from aiogram import BaseMiddleware, Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, TelegramObject
from sqlalchemy.event import listen
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot.notify import send_notices
from app.services.referral_service import Notice

logger = logging.getLogger(__name__)


class DbSessionMiddleware(BaseMiddleware):
    """One DB session per update.

    Handlers put Notices for *other* users into `data["outbox"]`; they're sent only
    after the change that caused them has been committed. Handlers commit early, before
    talking to Telegram, so a failed send can't roll back an invite; notices queued
    before such a commit still go out if the handler fails later.
    """

    def __init__(self, session_maker: async_sessionmaker[AsyncSession]):
        self.session_maker = session_maker

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        async with self.session_maker() as session:
            outbox: list[Notice] = []
            committed = 0

            def mark_committed(_: Any) -> None:
                nonlocal committed
                committed = len(outbox)

            listen(session.sync_session, "after_commit", mark_committed)
            data["session"] = session
            data["outbox"] = outbox
            try:
                result = await handler(event, data)
                await session.commit()
            except BaseException:
                # Also on cancellation (shutdown): what was committed still gets announced
                await session.rollback()
                await self._deliver(data["bot"], session, outbox[:committed])
                raise
            await self._deliver(data["bot"], session, outbox)
            return result

    @staticmethod
    async def _deliver(bot: Bot, session: AsyncSession, notices: list[Notice]) -> None:
        if not notices:
            return
        try:
            await send_notices(bot, session, notices)
        except Exception:
            logger.exception("Sending notices failed")


class ThrottleMiddleware(BaseMiddleware):
    """Drop messages and button presses that come faster than `rate` seconds per user."""

    def __init__(self, rate: float = 0.7):
        self.rate = rate
        self._last: dict[int, float] = {}

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        if user is None:
            return await handler(event, data)

        now = time.monotonic()
        if now - self._last.get(user.id, 0.0) < self.rate:
            if isinstance(event, CallbackQuery):
                with suppress(TelegramBadRequest):
                    await event.answer()
            return None
        self._last[user.id] = now
        if len(self._last) > 20_000:
            cutoff = now - 60
            self._last = {k: v for k, v in self._last.items() if v > cutoff}
        return await handler(event, data)
