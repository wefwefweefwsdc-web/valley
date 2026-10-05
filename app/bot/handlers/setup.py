"""Tells the admins a chat's numeric id: when the bot joins a group or channel, when a
group is upgraded to a supergroup, and on /chatid. A private group has no @username and
its t.me/+ invite link can't be looked up, so the admin page needs this id."""

import logging
from contextlib import suppress

from aiogram import Bot, F, Router
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import ChatMemberUpdated, Message

from app.bot import texts
from app.core.config import settings

logger = logging.getLogger(__name__)

router = Router(name="setup")

_IN = {ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR}
_OUT = {ChatMemberStatus.LEFT, ChatMemberStatus.KICKED}


async def notify_admins(bot: Bot, text: str) -> None:
    for admin_id in settings.telegram_admin_ids_list:
        # An admin who never started the bot can't be messaged; the id is logged anyway
        with suppress(TelegramAPIError):
            await bot.send_message(admin_id, text)


@router.my_chat_member(F.chat.type != ChatType.PRIVATE)
async def on_bot_membership(event: ChatMemberUpdated, bot: Bot) -> None:
    chat, new = event.chat, event.new_chat_member
    title = chat.title or str(chat.id)
    logger.info("Bot is now %s in %s %r, chat id %s", new.status, chat.type, title, chat.id)
    if new.status in _IN:
        is_admin = new.status == ChatMemberStatus.ADMINISTRATOR
        can_invite = bool(getattr(new, "can_invite_users", False))
        await notify_admins(bot, texts.chat_added(title, chat.type, chat.id, is_admin, can_invite))
    elif new.status in _OUT and event.old_chat_member.status not in _OUT:
        await notify_admins(bot, texts.chat_removed(title, chat.id))


@router.message(F.migrate_from_chat_id)
async def on_upgraded(message: Message, bot: Bot) -> None:
    chat = message.chat
    title = chat.title or str(chat.id)
    logger.info("%r was upgraded to a supergroup, chat id %s", title, chat.id)
    await notify_admins(bot, texts.chat_upgraded(title, message.migrate_from_chat_id, chat.id))


@router.message(Command("chatid"), F.chat.type != ChatType.PRIVATE)
async def chat_id(message: Message) -> None:
    # Admins only, so members of the mock group can't make the bot spam replies
    if message.from_user and message.from_user.id in settings.telegram_admin_ids_list:
        await message.reply(texts.chat_id_reply(message.chat.id))


@router.message(Command("id"), F.chat.type == ChatType.PRIVATE)
async def my_id(message: Message) -> None:
    # Anyone may ask: it's how the owner finds the id to put in TELEGRAM_ADMIN_IDS
    await message.answer(texts.your_id(message.from_user.id))
