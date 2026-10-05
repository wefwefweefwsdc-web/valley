from urllib.parse import quote

from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

from app.bot import texts
from app.models.referral import ReferralChannel

CHECK_SUBSCRIPTION = "sub:check"


def gate(channels: list[ReferralChannel]) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=c.title, url=c.join_url)] for c in channels]
    rows.append([InlineKeyboardButton(text=texts.BTN_CHECK, callback_data=CHECK_SUBSCRIPTION)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=texts.BTN_LINK), KeyboardButton(text=texts.BTN_PROGRESS)],
            [KeyboardButton(text=texts.BTN_TOP), KeyboardButton(text=texts.BTN_RULES)],
            [KeyboardButton(text=texts.BTN_USTAMA)],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


def invite(link: str) -> InlineKeyboardMarkup:
    """Under the post for friends: it opens the bot through the sender's link, and stays
    when the post is forwarded."""
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=texts.BTN_JOIN, url=link)]]
    )


def share(link: str, text: str) -> InlineKeyboardMarkup:
    url = f"https://t.me/share/url?url={quote(link, safe='')}&text={quote(text, safe='')}"
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=texts.BTN_SHARE, url=url)]]
    )


def group(link: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=texts.BTN_GROUP, url=link)]]
    )


def web_leaderboard(url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=texts.BTN_WEB_TOP, url=url)]]
    )
