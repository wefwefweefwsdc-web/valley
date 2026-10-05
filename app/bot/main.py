"""
Referral bot process (long polling).

Runs as its own Railway service from the same image. Only one poller may use a token at
a time, so keep this service at a single replica and never run it locally with the
production token.
"""

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramAPIError
from aiogram.types import BotCommand, BotCommandScopeAllPrivateChats
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import configure_mappers

# Every mapped model must be imported before the first query. The web app gets the OCR
# models through its routers; this process doesn't, and User.ocr_jobs refers to OCRJob.
import app.models  # noqa: F401
import app.models.ocr  # noqa: F401
from app.bot import texts
from app.bot.handlers import build_router
from app.bot.middlewares import DbSessionMiddleware, ThrottleMiddleware
from app.core.config import settings
from app.core.database import async_session_maker, engine
from app.core.telegram import TelegramNotConfiguredError, create_bot
from app.models.referral import ReferralCampaign

logger = logging.getLogger("app.bot")

ALLOWED_UPDATES = [
    "message",
    "callback_query",
    "chat_member",
    "my_chat_member",
    "chat_join_request",
]

# Updates are handled in parallel; bounded so a burst can't exhaust the DB pool (5 + 10)
MAX_CONCURRENT_UPDATES = 10

# On shutdown (a redeploy sends SIGTERM), how long to let in-flight updates finish. Keep
# it under the service's draining time, or the process is killed mid-way anyway.
DRAIN_SECONDS = 20

COMMANDS = [
    BotCommand(command="start", description="Start"),
    BotCommand(command="link", description="My invite link"),
    BotCommand(command="progress", description="My progress"),
    BotCommand(command="top", description="Leaderboard"),
    BotCommand(command="rules", description="How it works"),
]


async def wait_for_schema(timeout: float = 300) -> None:
    """The web service runs migrations on deploy; wait until the referral tables exist."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        try:
            async with async_session_maker() as session:
                await session.execute(select(ReferralCampaign.id).limit(1))
            return
        except (DBAPIError, OSError) as e:
            # Missing table or database not reachable yet; anything else is a real bug
            if loop.time() > deadline:
                raise
            logger.info("Waiting for the database schema: %s", e.__class__.__name__)
            await asyncio.sleep(5)


async def drain_updates(dispatcher: Dispatcher) -> None:
    """Runs after polling stops and before the bot session closes: updates already taken
    from Telegram won't be sent again, so let their handlers finish."""
    pending = set(dispatcher._handle_update_tasks)
    if not pending:
        return
    logger.info("Finishing %d in-flight updates", len(pending))
    _, still_running = await asyncio.wait(pending, timeout=DRAIN_SECONDS)
    if still_running:
        logger.warning("%d updates were still running at shutdown", len(still_running))


async def set_profile_texts(bot: Bot) -> None:
    """The "What can this bot do?" screen and the profile blurb. Cosmetic, so never fatal."""
    try:
        if (await bot.get_my_description()).description != texts.BOT_DESCRIPTION:
            await bot.set_my_description(texts.BOT_DESCRIPTION)
        current = (await bot.get_my_short_description()).short_description
        if current != texts.BOT_SHORT_DESCRIPTION:
            await bot.set_my_short_description(texts.BOT_SHORT_DESCRIPTION)
    except TelegramAPIError as e:
        logger.warning("Couldn't set the bot description: %s", e)


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    # A broken model mapping would otherwise surface as a failed query in every handler
    configure_mappers()
    try:
        bot = create_bot()
    except TelegramNotConfiguredError:
        logger.error("TELEGRAM_BOT_TOKEN is not set, so the referral bot can't start.")
        raise SystemExit(1) from None

    try:
        await wait_for_schema()
        me = await bot.get_me()
        logger.info(
            "Starting @%s with %d admin ids", me.username, len(settings.telegram_admin_ids_list)
        )

        dp = Dispatcher(bot_username=me.username)
        dp.update.outer_middleware(DbSessionMiddleware(async_session_maker))
        throttle = ThrottleMiddleware()
        dp.message.middleware(throttle)
        dp.callback_query.middleware(throttle)
        dp.include_router(build_router())
        dp.shutdown.register(drain_updates)

        await bot.delete_webhook(drop_pending_updates=False)
        await bot.set_my_commands(COMMANDS, scope=BotCommandScopeAllPrivateChats())
        await set_profile_texts(bot)
        await dp.start_polling(
            bot,
            allowed_updates=ALLOWED_UPDATES,
            handle_signals=True,
            tasks_concurrency_limit=MAX_CONCURRENT_UPDATES,
        )
    finally:
        await bot.session.close()
        await engine.dispose()
