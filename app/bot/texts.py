"""Everything the bot says. Short, plain English, HTML parse mode."""

import re
from collections.abc import Sequence
from datetime import UTC, date, datetime
from html import escape, unescape

from app.models.referral import ReferralCampaign, ReferralChannel
from app.services.referral_service import (
    DEFAULT_PRIZES,
    TASHKENT,
    as_utc,
    prizes,
    upcoming_mock_date,
)

MEDALS = ("🥇", "🥈", "🥉")

# The SAT days of the 2026-27 school year. Source: College Board (satsuite.collegeboard.org).
# Add the next school year's days once they're published, every year: past the last day
# here, the texts stop naming the SAT after the mock and just say "your real SAT".
SAT_DAYS = (
    date(2026, 10, 3),
    date(2026, 11, 7),
    date(2026, 12, 5),
    date(2027, 3, 6),
    date(2027, 5, 1),
    date(2027, 6, 5),
)
# The SAT after the mock is named only this many days ahead at most (they're 4-5 weeks apart)
MAX_HOOK_GAP = 40
# A longer 1st prize is left out of the one-line prize teasers
FIRST_PRIZE_MAX = 40

BTN_LINK = "My link"
BTN_PROGRESS = "My progress"
BTN_TOP = "Leaderboard"
BTN_RULES = "Rules"
BTN_CHECK = "I've subscribed ✓"
BTN_SHARE = "Share my link"
BTN_JOIN = "🎯 Unlock the SAT mock"
BTN_GROUP = "Join the private group"
BTN_WEB_TOP = "Full leaderboard"


def next_sat(after: date) -> date | None:
    """The first SAT day after `after` (never `after` itself), or None past the last we know."""
    return next((day for day in SAT_DAYS if day > after), None)


def _date(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(TASHKENT).strftime("%d %b, %H:%M") + " (Tashkent)"


def _day(day: date) -> str:
    """ "2 October" """
    return f"{day.day} {day:%B}"


def _ends_at(campaign: ReferralCampaign) -> datetime | None:
    """When invites stop counting, in Tashkent."""
    return as_utc(campaign.ends_at).astimezone(TASHKENT) if campaign.ends_at else None


def _end_day(campaign: ReferralCampaign) -> str | None:
    """ "5 October": the day invites stop counting."""
    ends_at = _ends_at(campaign)
    return _day(ends_at.date()) if ends_at else None


def _end_time(campaign: ReferralCampaign) -> str | None:
    """ "5 October, 23:59": the minute invites stop counting."""
    ends_at = _ends_at(campaign)
    return f"{_day(ends_at.date())}, {ends_at:%H:%M}" if ends_at else None


def _until(campaign: ReferralCampaign) -> str:
    """ " (invites count until 5 October)", or nothing when the challenge has no end."""
    end = _end_day(campaign)
    return f" (invites count until {end})" if end else ""


def _utf16_length(text: str) -> int:
    """Length as Telegram counts it, in UTF-16 units: an emoji takes two."""
    return len(text.encode("utf-16-le")) // 2


def _count(n: int, word: str) -> str:
    """ "1 friend", "5 friends" """
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _place(index: int) -> str:
    return MEDALS[index] if index < len(MEDALS) else f"{index + 1}."


def _prize_lines(items: Sequence[str]) -> str:
    return "\n".join(f"{_place(i)} {p}" for i, p in enumerate(items))


def prize_list(campaign: ReferralCampaign, html: bool = True) -> str:
    """One line per prize, 1st place first: "🥇 Free SAT seat ($111)". Plain text with
    `html=False`."""
    items = prizes(campaign)
    return _prize_lines([escape(p) for p in items] if html else items)


def _winners(places: int) -> str:
    return "The top inviter wins" if places == 1 else f"The top {places} inviters win"


def winners_heading(campaign: ReferralCampaign) -> str:
    return _winners(len(prizes(campaign)))


def _prize_teaser(campaign: ReferralCampaign, html: bool) -> str:
    """The prizes in one line: "The top 3 inviters win prizes. 1st place: Free SAT seat ($111)."
    A 1st prize longer than FIRST_PRIZE_MAX is left out."""
    items = prizes(campaign)
    fits = len(items[0]) <= FIRST_PRIZE_MAX
    first = escape(items[0]) if html else items[0]
    if len(items) == 1:
        return f"The top inviter wins: {first}." if fits else "The top inviter wins a prize."
    heading = f"{_winners(len(items))} prizes"
    return f"{heading}. 1st place: {first}." if fits else f"{heading}."


def _sat_after(mock: date | None) -> date | None:
    """The SAT the mock gets people ready for: the next one, when it's close enough to name."""
    if mock is None:
        return None
    sat = next_sat(mock)
    return sat if sat and (sat - mock).days <= MAX_HOOK_GAP else None


def _before(mock: date, sat: date) -> str:
    """ "the day before", "18 days before" """
    gap = (sat - mock).days
    return "the day before" if gap == 1 else f"{gap} days before"


def _headline(mock: date | None) -> str:
    """ "Don't take the October SAT without this mock", naming the SAT after the mock."""
    sat = _sat_after(mock)
    which = f"the {sat:%B} SAT" if sat else "your real SAT"
    return f"Don't take {which} without this mock"


def _mock_day_line(mock: date | None, html: bool) -> str:
    """A new line "📅 Mock exam: 2 October, the day before the real SAT", or nothing
    without a mock."""
    if mock is None:
        return ""
    day = f"<b>{_day(mock)}</b>" if html else _day(mock)
    sat = _sat_after(mock)
    return f"\n📅 Mock exam: {day}" + (f", {_before(mock, sat)} the real SAT" if sat else "")


def _mock_line(campaign: ReferralCampaign) -> str:
    mock = upcoming_mock_date(campaign)
    return f"\n📅 Mock exam: <b>{_day(mock)}</b>, on our website" if mock else ""


# What the mock gives, in the post and in the share texts. Plain text that is also valid
# HTML: keep &, < and > out of it.
SCORE_LINE = "📊 You get a 400–1600 score and a report on your weak topics."
WHAT_YOU_GET = (
    "SAT VALLEY's online mock is a full SAT copied from a real one: adaptive modules, a timer "
    f"and Desmos, like on test day.\n{SCORE_LINE}"
)

# Plain text (no HTML). Telegram limits: description 512, short description 120, in UTF-16
# units. The description is the "What can this bot do?" screen shown before a user taps
# Start, the first thing a friend sees after tapping an invite link. It is set once at
# startup, so it names the default prizes and no dates or counts.
BOT_DESCRIPTION = (
    f"🎯 {_headline(None)}.\n\n"
    f"{WHAT_YOU_GET}\n\n"
    "🔓 Join our channels and invite friends to unlock it.\n"
    f"🏆 {_winners(len(DEFAULT_PRIZES))}:\n"
    f"{_prize_lines(DEFAULT_PRIZES)}\n\n"
    "Tap Start 👇"
)


def _short_description() -> str:
    """With the 1st prize while it fits in Telegram's 120."""
    text = (
        "A full mock copied from a real SAT. Invite friends to unlock it. "
        f"Top {len(DEFAULT_PRIZES)} inviters win prizes"
    )
    with_first = f"{text}. 1st: {DEFAULT_PRIZES[0]}."
    return with_first if _utf16_length(with_first) <= 120 else f"{text}."


BOT_SHORT_DESCRIPTION = _short_description()


def welcome(campaign: ReferralCampaign) -> str:
    if campaign.welcome_text:
        return escape(campaign.welcome_text)
    mock = upcoming_mock_date(campaign)
    sat = _sat_after(mock)
    if mock and sat:
        when = (
            f"📅 A full online SAT mock on <b>{_day(mock)}</b>, {_before(mock, sat)} the "
            f"{sat:%B} SAT."
        )
    elif mock:
        when = f"📅 A full online SAT mock on <b>{_day(mock)}</b>, before your real SAT."
    else:
        when = "📝 Take a full online SAT mock before your real SAT."
    return (
        "<b>Welcome to SAT VALLEY 🎯</b>\n\n"
        f"{when}\n"
        f"{SCORE_LINE}\n"
        f"🔓 To unlock it, join {_channels(campaign)} and invite "
        f"{_count(campaign.required_invites, 'friend')}.\n"
        f"🏆 {_prize_teaser(campaign, html=True)}"
    )


def gate() -> str:
    return (
        f"<b>Join our channels</b>\n\nSubscribe to each channel below, then tap <b>{BTN_CHECK}</b>."
    )


def still_missing(missing: list[ReferralChannel]) -> str:
    names = ", ".join(c.title for c in missing)
    return f"You haven't joined: {names}"[:190]


def check_unavailable() -> str:
    return "We can't verify subscriptions right now. Please try again in a few minutes."


def subscription_confirmed() -> str:
    return f"You're all set ✓\nTap <b>{BTN_LINK}</b> to get your invite link."


def rules(campaign: ReferralCampaign) -> str:
    if campaign.rules_text:
        return escape(campaign.rules_text)
    mock = upcoming_mock_date(campaign)
    code = (
        f"We post the access code for the <b>{_day(mock)}</b> mock there."
        if mock
        else "We post the mock's access code there."
    )
    text = (
        "<b>How it works</b>\n\n"
        f"1. Tap <b>{BTN_LINK}</b> and forward your post to friends.\n"
        "2. A friend counts once they start the bot through your link and join "
        f"{_channels(campaign, every=True)}.\n"
        f"3. At <b>{_count(campaign.required_invites, 'invite')}</b> you can join the private "
        f"group. {code}\n\n"
        f"🏆 <b>{winners_heading(campaign)}</b>\n{prize_list(campaign)}"
    )
    end = _end_time(campaign)
    if end:
        text += f"\n⏳ Invites count until {end} (Tashkent)."
    return text + (
        "\n\n<b>Fair play</b>\n"
        "• Only friends new to the bot count. You can't invite yourself.\n"
        "• If a friend leaves a channel, that invite stops counting. We check every invite "
        "before we name the winners."
    )


def invite_link(bot_username: str, ref_code: str) -> str:
    return f"https://t.me/{bot_username}?start={ref_code}"


# A photo caption, counted after the HTML is parsed
CAPTION_LIMIT = 1024


def visible_length(text: str) -> int:
    """Length as Telegram counts it: tags removed, entities decoded, in UTF-16 units."""
    return _utf16_length(unescape(re.sub(r"<[^>]+>", "", text)))


def _channels(campaign: ReferralCampaign, every: bool = False) -> str:
    """ "3 channels" ("all 3 channels" with `every`), following the campaign's channel list."""
    count = sum(1 for c in campaign.channels if c.is_active)
    if count == 1:
        return "our channel"
    if count == 0:
        return "our channels"
    return f"all {count} channels" if every else f"{count} channels"


def card(campaign: ReferralCampaign, link: str) -> str:
    """The post users forward as it is, so it speaks to the friend who gets it.
    The caption of the teacher's photo: at most CAPTION_LIMIT."""
    mock = upcoming_mock_date(campaign)
    by = f" by <b>{_day(mock)}</b>" if mock else ""
    return (
        f"<b>{_headline(mock)} 🎯</b>{_mock_day_line(mock, html=True)}\n\n"
        f"{WHAT_YOU_GET}\n\n"
        f"🏆 <b>{winners_heading(campaign)}</b>{_until(campaign)}:\n{prize_list(campaign)}\n\n"
        f"🔓 To unlock the mock: start the bot, join {_channels(campaign)} and invite "
        f"{_count(campaign.required_invites, 'friend')}{by}.\n"
        "👇 Start here:\n"
        f"{link}"
    )


def card_note(campaign: ReferralCampaign, count: int) -> str:
    """Sent to the user under the post, never forwarded: what to do with it, and progress."""
    n = campaign.required_invites
    text = (
        "👆 <b>Forward this post</b> to friends and SAT study groups. It has your personal "
        "link.\n\n"
    )
    if count < n:
        mock = upcoming_mock_date(campaign)
        if mock:
            text += (
                f"📅 The mock is on <b>{_day(mock)}</b>. Reach {_count(n, 'invite')} in time to "
                "take it.\n"
            )
        return text + f"📈 Progress: <b>{count}/{n}</b>"
    extra = f" · {_count(count, 'invite')}" if count > n else ""
    places = len(prizes(campaign))
    keep_going = (
        "the top inviter wins the prize."
        if places == 1
        else f"the top {places} inviters win prizes."
    )
    return f"{text}📈 Progress: <b>{n}/{n}</b>{extra}\n🏆 Keep going: {keep_going}"


def share_text(campaign: ReferralCampaign) -> str:
    """Plain text that Telegram's share button sends under the link. It arrives without the
    photo, so it tells the whole story on its own."""
    mock = upcoming_mock_date(campaign)
    by = f" by {_day(mock)}" if mock else ""
    return (
        f"👆 {_headline(mock)}.{_mock_day_line(mock, html=False)}\n\n"
        f"{WHAT_YOU_GET}\n\n"
        f"🏆 {winners_heading(campaign)}{_until(campaign)}:\n"
        f"{prize_list(campaign, html=False)}\n\n"
        f"🔓 To unlock it: tap the link above, join {_channels(campaign)} and invite "
        f"{_count(campaign.required_invites, 'friend')}{by}."
    )


def share_text_short(campaign: ReferralCampaign) -> str:
    """For when Telegram refuses the full share text in a button."""
    mock = upcoming_mock_date(campaign)
    on = f" on {_day(mock)}" if mock else ""
    return (
        f"👆 {_headline(mock)}. SAT VALLEY's full mock{on} is copied from a real SAT. "
        f"{_prize_teaser(campaign, html=False)}"
    )


def _bar(count: int, n: int) -> str:
    filled = min(count, n)
    return "●" * filled + "○" * (n - filled) if n <= 10 else f"{min(count, n)}/{n}"


def progress(
    campaign: ReferralCampaign,
    counted: int,
    pending: int,
    rank: int | None,
    ranked: int,
    unlocked: bool,
) -> str:
    n = campaign.required_invites
    lines = [
        "<b>Your progress</b>",
        "",
        f"{_bar(counted, n)}  <b>{counted}</b> counted",
    ]
    if pending:
        lines.append(f"{pending} invited, not yet in all channels")
    lines.append(f"Rank: <b>#{rank}</b> of {ranked}" if rank else "Rank: not ranked yet")
    lines.append("")
    if unlocked:
        places = len(prizes(campaign))
        lines.append(
            "🔓 Private group unlocked. "
            + (
                "Keep inviting to win the prize."
                if places == 1
                else f"Keep inviting: the top {places} inviters win prizes."
            )
        )
    elif counted >= n:
        lines.append("🔓 Unlocked. The group link will be shared soon.")
    else:
        left = n - counted
        lines.append(
            f"{left} more {'invite' if left == 1 else 'invites'} to unlock the private group."
        )
    return "\n".join(lines) + _mock_line(campaign)


def leaderboard(
    campaign: ReferralCampaign, rows: list[tuple[int, str, int]], me: tuple[int | None, int]
) -> str:
    prizes_block = f"\n\n🏆 <b>{winners_heading(campaign)}</b>\n{prize_list(campaign)}"
    if not rows:
        return "<b>Leaderboard</b>\n\nNo counted invites yet. Be the first." + prizes_block
    lines = ["<b>Leaderboard</b>", ""]
    for rank, name, invites in rows:
        lines.append(f"{_place(rank - 1)} {escape(name)} · {invites}")
    my_rank, my_invites = me
    lines.append("")
    lines.append(f"You: <b>#{my_rank}</b> · {my_invites}" if my_rank else "You: not ranked yet")
    return "\n".join(lines) + prizes_block


def no_campaign() -> str:
    return (
        "<b>SAT VALLEY</b>\n\n"
        "No invite challenge is running right now. We'll announce the next one in our channels."
    )


def not_started(campaign: ReferralCampaign) -> str:
    when = _date(campaign.starts_at) if campaign.starts_at else "soon"
    return f"<b>{escape(campaign.title)}</b>\n\nThe challenge opens on {when}. Come back then."


def closed(campaign: ReferralCampaign) -> str:
    if campaign.finalized_at:
        return "This challenge has ended. Thanks for taking part. The results are on our website."
    return "The challenge is closed. New invites no longer count. Results will be announced soon."


# ===== Notifications =====


def invite_counted(name: str, count: int, required: int, restored: bool) -> str:
    who = escape(name)
    head = f"{who} is back in all channels" if restored else f"<b>+1 invite</b> · {who} joined"
    if count < required:
        return f"{head}\nProgress: <b>{count}/{required}</b>"
    return f"{head}\nYou have <b>{count}</b> invites. Keep going: the top inviters win prizes."


def qualified(count: int) -> str:
    return (
        "🔓 <b>Unlocked</b>\n\n"
        f"You've reached {_count(count, 'invite')}. Request to join the private mock-exam group "
        "below; "
        "you'll be approved automatically."
    )


def invite_revoked(name: str, count: int, required: int) -> str:
    return (
        f"{escape(name)} left one of our channels, so that invite no longer counts.\n"
        f"Progress: <b>{count}/{required}</b>"
    )


def join_approved() -> str:
    return (
        "<b>You're in.</b> Welcome to the private group. "
        "The mock-exam access code will be posted there."
    )


def join_declined(
    counted: int,
    required: int,
    subscribed: bool | None,
    known: bool,
    missing: Sequence[ReferralChannel] = (),
) -> str:
    """`subscribed` is None when the channels weren't checked (not enough invites).
    `missing` lists the channels to join, e.g. one added after the user signed up."""
    if not known:
        return "Start this bot and invite friends first to join the private group."
    if subscribed is False:
        if not missing:
            return "Your request was declined: please rejoin all our channels, then request again."
        links = "\n".join(
            f'• <a href="{escape(c.join_url)}">{escape(c.title)}</a>' for c in missing
        )
        which = "this channel" if len(missing) == 1 else "these channels"
        return f"Your request was declined. Join {which} first, then request again:\n{links}"
    return (
        f"Your request was declined: you have {counted}/{required} counted invites. "
        f"Reach {required} to join."
    )


def blocked_from_challenge() -> str:
    return (
        "Your participation in this challenge has been suspended. Contact us if this is a mistake."
    )


# ===== Setup (sent to TELEGRAM_ADMIN_IDS) =====

_CHAT_KINDS = {"channel": "channel", "supergroup": "group", "group": "basic group"}


def chat_added(title: str, kind: str, chat_id: int, is_admin: bool, can_invite: bool) -> str:
    """The bot was added to (or promoted in) a group or channel."""
    lines = [
        f"I'm now in <b>{escape(title)}</b> ({_CHAT_KINDS.get(kind, kind)}).",
        f"Chat ID: <code>{chat_id}</code>",
        "",
    ]
    if kind == "group":
        lines.append(
            "This is a basic group, which can't be the private group. Telegram upgrades it to "
            "a supergroup when you, for example, set Chat history for new members to Visible. "
            "The chat ID changes then, and I'll send you the new one."
        )
    elif not is_admin:
        lines.append("I'm not an admin here yet. Make me an admin so I can check members.")
    elif kind == "supergroup" and not can_invite:
        lines.append(
            "To use this as the private group, also give me the right to invite users via link."
        )
    elif kind == "channel":
        lines.append(
            "Add it in Admin → Marketing → Referrals by its @username, or by this chat ID "
            "if it's private."
        )
    else:
        lines.append("Paste the chat ID into Admin → Marketing → Referrals on the website.")
    return "\n".join(lines)


def chat_removed(title: str, chat_id: int) -> str:
    return (
        f"I was removed from <b>{escape(title)}</b> (<code>{chat_id}</code>).\n"
        "If it's one of the challenge's channels or its private group, add me back as an admin."
    )


def chat_upgraded(title: str, old_id: int, new_id: int) -> str:
    return (
        f"<b>{escape(title)}</b> was upgraded to a supergroup, so its chat ID changed.\n"
        f"New chat ID: <code>{new_id}</code> (was <code>{old_id}</code>)"
    )


def chat_id_reply(chat_id: int) -> str:
    return f"Chat ID: <code>{chat_id}</code>"


def your_id(user_id: int) -> str:
    return f"Your Telegram ID: <code>{user_id}</code>"
