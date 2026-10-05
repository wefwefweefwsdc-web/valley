"""Everything the bot says. To'liq o'zbek tilida (lotin), HTML parse mode.

The audience is mathematics teachers in Uzbekistan who want the 50% salary supplement
("ustama") that a Digital SAT Math score of 750+ gives them. Facts about the ustama are
in USTAMA_INFO, sourced in docs/sat-ustama-research.md; re-check them when the rules change.
"""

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

BRAND = "Azizbek SAT USTAMA"

MEDALS = ("🥇", "🥈", "🥉")

MONTHS = (
    "yanvar",
    "fevral",
    "mart",
    "aprel",
    "may",
    "iyun",
    "iyul",
    "avgust",
    "sentabr",
    "oktabr",
    "noyabr",
    "dekabr",
)

# The SAT days of the 2026-27 school year. Source: College Board (satsuite.collegeboard.org).
# Add the next school year's days once they're published, every year: past the last day
# here, the texts stop naming the SAT after the mock and just say "haqiqiy SAT".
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

BTN_LINK = "🔗 Mening havolam"
BTN_PROGRESS = "📈 Natijam"
BTN_TOP = "🏆 Reyting"
BTN_RULES = "📋 Qoidalar"
BTN_USTAMA = "📘 SAT ustama haqida"
BTN_CHECK = "Obuna bo'ldim ✓"
BTN_SHARE = "Havolani ulashish"
BTN_JOIN = "🎯 Yopiq guruhga kirish"
BTN_GROUP = "Yopiq guruhga qo'shilish"
BTN_WEB_TOP = "To'liq reyting (sayt)"


def next_sat(after: date) -> date | None:
    """The first SAT day after `after` (never `after` itself), or None past the last we know."""
    return next((day for day in SAT_DAYS if day > after), None)


def _month(day: date) -> str:
    return MONTHS[day.month - 1]


def _day(day: date) -> str:
    """ "2-oktabr" """
    return f"{day.day}-{_month(day)}"


def _date(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    local = dt.astimezone(TASHKENT)
    return f"{_day(local.date())}, {local:%H:%M} (Toshkent vaqti)"


def _ends_at(campaign: ReferralCampaign) -> datetime | None:
    """When invites stop counting, in Tashkent."""
    return as_utc(campaign.ends_at).astimezone(TASHKENT) if campaign.ends_at else None


def _end_day(campaign: ReferralCampaign) -> str | None:
    """ "5-oktabr": the day invites stop counting."""
    ends_at = _ends_at(campaign)
    return _day(ends_at.date()) if ends_at else None


def _end_time(campaign: ReferralCampaign) -> str | None:
    """ "5-oktabr, 23:59": the minute invites stop counting."""
    ends_at = _ends_at(campaign)
    return f"{_day(ends_at.date())}, {ends_at:%H:%M}" if ends_at else None


def _until(campaign: ReferralCampaign) -> str:
    """ " (takliflar 5-oktabrgacha hisoblanadi)", or nothing when the challenge has no end."""
    end = _end_day(campaign)
    return f" (takliflar {end}gacha hisoblanadi)" if end else ""


def _utf16_length(text: str) -> int:
    """Length as Telegram counts it, in UTF-16 units: an emoji takes two."""
    return len(text.encode("utf-16-le")) // 2


def _count(n: int, word: str) -> str:
    """ "5 ta do'st". Uzbek keeps the noun singular after a number."""
    return f"{n} ta {word}"


def _place(index: int) -> str:
    return MEDALS[index] if index < len(MEDALS) else f"{index + 1}."


def _prize_lines(items: Sequence[str]) -> str:
    return "\n".join(f"{_place(i)} {p}" for i, p in enumerate(items))


def prize_list(campaign: ReferralCampaign, html: bool = True) -> str:
    """One line per prize, 1st place first: "🥇 Bepul SAT imtihoni ($111)". Plain text with
    `html=False`."""
    items = prizes(campaign)
    return _prize_lines([escape(p) for p in items] if html else items)


def _winners(places: int) -> str:
    return (
        "Eng ko'p taklif qilgan ishtirokchi yutadi"
        if places == 1
        else f"Eng ko'p taklif qilgan {places} kishi yutadi"
    )


def winners_heading(campaign: ReferralCampaign) -> str:
    return _winners(len(prizes(campaign)))


def _prize_teaser(campaign: ReferralCampaign, html: bool) -> str:
    """The prizes in one line: "Eng faol 3 kishi sovg'a yutadi. 1-o'rin: ...".
    A 1st prize longer than FIRST_PRIZE_MAX is left out."""
    items = prizes(campaign)
    fits = len(items[0]) <= FIRST_PRIZE_MAX
    first = escape(items[0]) if html else items[0]
    if len(items) == 1:
        return (
            f"Eng faol ishtirokchi yutug'i: {first}."
            if fits
            else "Eng faol ishtirokchi sovg'a yutadi."
        )
    heading = f"Eng faol {len(items)} kishi sovg'a yutadi"
    return f"{heading}. 1-o'rin: {first}." if fits else f"{heading}."


def _sat_after(mock: date | None) -> date | None:
    """The SAT the mock gets people ready for: the next one, when it's close enough to name."""
    if mock is None:
        return None
    sat = next_sat(mock)
    return sat if sat and (sat - mock).days <= MAX_HOOK_GAP else None


def _before(mock: date, sat: date) -> str:
    """ "bir kun oldin", "18 kun oldin" """
    gap = (sat - mock).days
    return "bir kun oldin" if gap == 1 else f"{gap} kun oldin"


def _headline(mock: date | None) -> str:
    """ "Oktabr SAT'ida Math 750+ oling — maoshga 50% ustama", naming the SAT after the
    mock when there is one."""
    sat = _sat_after(mock)
    if sat:
        return f"{_month(sat).capitalize()} SAT'ida Math 750+ oling — maoshga 50% ustama"
    return "SAT Math 750+ — maoshingizga 50% ustama"


def _mock_day_line(mock: date | None, html: bool) -> str:
    """A new line "📅 Mock imtihon: 2-oktabr, haqiqiy SAT'dan bir kun oldin", or nothing
    without a mock."""
    if mock is None:
        return ""
    day = f"<b>{_day(mock)}</b>" if html else _day(mock)
    sat = _sat_after(mock)
    return f"\n📅 Mock imtihon: {day}" + (f", haqiqiy SAT'dan {_before(mock, sat)}" if sat else "")


def _mock_line(campaign: ReferralCampaign) -> str:
    mock = upcoming_mock_date(campaign)
    return f"\n📅 Mock imtihon: <b>{_day(mock)}</b>, saytimizda" if mock else ""


# The 2026 rule in one line, shared by the posts. Plain text that is also valid HTML: keep
# &, < and > out of it.
USTAMA_LINE = (
    "💰 Digital SAT Math bo'limidan 750+ ball olgan matematika o'qituvchisiga har oy tarif "
    "stavkasining 50% miqdorida ustama to'lanadi."
)
# What the private group gives. Same rule: no &, < or >.
WHAT_YOU_GET = (
    f"{BRAND} — matematika o'qituvchilari uchun SAT Math 750+ ga tayyorlov: yopiq guruhda "
    "real SAT'ga o'xshash mock imtihon, tahlil va 750+ uchun strategiyalar."
)

# Plain text (no HTML). Telegram limits: description 512, short description 120, in UTF-16
# units. The description is the "What can this bot do?" screen shown before a user taps
# Start, the first thing a friend sees after tapping an invite link. It is set once at
# startup, so it names the default prizes and no dates or counts.
BOT_DESCRIPTION = (
    f"🎯 {_headline(None)}.\n\n"
    f"{USTAMA_LINE}\n\n"
    "🔓 Kanallarimizga obuna bo'ling va hamkasblaringizni taklif qiling — yopiq guruh "
    "ochiladi.\n"
    f"🏆 {_winners(len(DEFAULT_PRIZES))}:\n"
    f"{_prize_lines(DEFAULT_PRIZES)}\n\n"
    "Boshlash uchun «Start»ni bosing 👇"
)


def _short_description() -> str:
    """With the 1st prize while it fits in Telegram's 120."""
    text = "SAT Math 750+ = maoshga 50% ustama. Hamkasblarni taklif qiling, sovg'alar yuting"
    with_first = f"{text}. 1-o'rin: {DEFAULT_PRIZES[0]}."
    return with_first if _utf16_length(with_first) <= 120 else f"{text}."


BOT_SHORT_DESCRIPTION = _short_description()


def welcome(campaign: ReferralCampaign) -> str:
    if campaign.welcome_text:
        return escape(campaign.welcome_text)
    mock = upcoming_mock_date(campaign)
    sat = _sat_after(mock)
    if mock and sat:
        when = (
            f"📅 <b>{_day(mock)}</b> kuni to'liq SAT Math mock imtihoni — {_month(sat)} "
            f"SAT'idan {_before(mock, sat)}."
        )
    elif mock:
        when = f"📅 <b>{_day(mock)}</b> kuni to'liq SAT Math mock imtihoni."
    else:
        when = "📝 Haqiqiy SAT'dan oldin o'zingizni to'liq mock imtihonda sinab ko'ring."
    return (
        f"<b>{BRAND} botiga xush kelibsiz 🎯</b>\n\n"
        f"{USTAMA_LINE}\n"
        f"{when}\n"
        f"🔓 Yopiq guruhga kirish uchun {_channels(campaign)} obuna bo'ling va "
        f"{_count(campaign.required_invites, 'hamkasb')}ingizni taklif qiling.\n"
        f"🏆 {_prize_teaser(campaign, html=True)}\n\n"
        f"Ustama haqida batafsil: <b>{BTN_USTAMA}</b>"
    )


def gate() -> str:
    return (
        "<b>Kanallarimizga obuna bo'ling</b>\n\n"
        f"Quyidagi har bir kanalga obuna bo'ling, so'ng <b>{BTN_CHECK}</b> tugmasini bosing."
    )


def still_missing(missing: list[ReferralChannel]) -> str:
    names = ", ".join(c.title for c in missing)
    return f"Siz hali obuna bo'lmagansiz: {names}"[:190]


def check_unavailable() -> str:
    return "Hozir obunani tekshira olmayapmiz. Iltimos, bir necha daqiqadan so'ng urinib ko'ring."


def subscription_confirmed() -> str:
    return f"Hammasi tayyor ✓\nTaklif havolangizni olish uchun <b>{BTN_LINK}</b> tugmasini bosing."


def subscription_ok_alert() -> str:
    return "Obuna tasdiqlandi ✓"


def use_menu() -> str:
    return "Quyidagi menyudan foydalaning 👇"


def rules(campaign: ReferralCampaign) -> str:
    if campaign.rules_text:
        return escape(campaign.rules_text)
    mock = upcoming_mock_date(campaign)
    code = (
        f"<b>{_day(mock)}</b> kungi mock imtihonga kirish kodi o'sha yerda e'lon qilinadi."
        if mock
        else "Mock imtihonga kirish kodi o'sha yerda e'lon qilinadi."
    )
    text = (
        "<b>Qanday ishlaydi?</b>\n\n"
        f"1. <b>{BTN_LINK}</b> tugmasini bosing va postingizni hamkasblaringizga yuboring.\n"
        "2. Hamkasbingiz botni sizning havolangiz orqali ishga tushirib, "
        f"{_channels(campaign, every=True)} obuna bo'lsa, taklif hisoblanadi.\n"
        f"3. <b>{_count(campaign.required_invites, 'taklif')}</b>ga yetganingizda yopiq "
        f"guruhga qo'shila olasiz. {code}\n\n"
        f"🏆 <b>{winners_heading(campaign)}</b>\n{prize_list(campaign)}"
    )
    end = _end_time(campaign)
    if end:
        text += f"\n⏳ Takliflar {end} gacha (Toshkent vaqti) hisoblanadi."
    return text + (
        "\n\n<b>Halol o'yin</b>\n"
        "• Faqat botni birinchi marta ishga tushirgan odamlar hisoblanadi. O'zingizni taklif "
        "qila olmaysiz.\n"
        "• Agar taklif qilingan odam kanaldan chiqib ketsa, u hisobdan olib tashlanadi. "
        "G'oliblarni e'lon qilishdan oldin har bir taklif tekshiriladi."
    )


def invite_link(bot_username: str, ref_code: str) -> str:
    return f"https://t.me/{bot_username}?start={ref_code}"


# A photo caption, counted after the HTML is parsed
CAPTION_LIMIT = 1024


def visible_length(text: str) -> int:
    """Length as Telegram counts it: tags removed, entities decoded, in UTF-16 units."""
    return _utf16_length(unescape(re.sub(r"<[^>]+>", "", text)))


def _channels(campaign: ReferralCampaign, every: bool = False) -> str:
    """ "3 ta kanalimizga" ("barcha 3 ta kanalimizga" with `every`), in the dative case the
    sentences around it need, following the campaign's channel list."""
    count = sum(1 for c in campaign.channels if c.is_active)
    if count == 1:
        return "kanalimizga"
    if count == 0:
        return "kanallarimizga"
    return f"barcha {count} ta kanalimizga" if every else f"{count} ta kanalimizga"


def card(campaign: ReferralCampaign, link: str) -> str:
    """The post users forward as it is, so it speaks to the colleague who gets it.
    The caption of the teacher's photo: at most CAPTION_LIMIT."""
    mock = upcoming_mock_date(campaign)
    by = f" ({_day(mock)}gacha)" if mock else ""
    return (
        f"<b>{_headline(mock)} 🎯</b>{_mock_day_line(mock, html=True)}\n\n"
        f"{USTAMA_LINE}\n\n"
        f"{WHAT_YOU_GET}\n\n"
        f"🏆 <b>{winners_heading(campaign)}</b>{_until(campaign)}:\n{prize_list(campaign)}\n\n"
        f"🔓 Yopiq guruhga kirish uchun: botni ishga tushiring, {_channels(campaign)} obuna "
        f"bo'ling va {_count(campaign.required_invites, 'hamkasb')}ingizni taklif qiling{by}.\n"
        "👇 Shu yerdan boshlang:\n"
        f"{link}"
    )


def card_note(campaign: ReferralCampaign, count: int) -> str:
    """Sent to the user under the post, never forwarded: what to do with it, and progress."""
    n = campaign.required_invites
    text = (
        "👆 <b>Ushbu postni</b> hamkasblaringizga, o'qituvchilar guruhlari va kanallariga "
        "yuboring. Unda sizning shaxsiy havolangiz bor.\n\n"
    )
    if count < n:
        mock = upcoming_mock_date(campaign)
        if mock:
            text += (
                f"📅 Mock imtihon <b>{_day(mock)}</b> kuni. Unda qatnashish uchun shu kungacha "
                f"{_count(n, 'taklif')}ga yeting.\n"
            )
        return text + f"📈 Natija: <b>{count}/{n}</b>"
    extra = f" · {_count(count, 'taklif')}" if count > n else ""
    places = len(prizes(campaign))
    keep_going = (
        "eng ko'p taklif qilgan ishtirokchi sovg'a yutadi."
        if places == 1
        else f"eng ko'p taklif qilgan {places} kishi sovg'a yutadi."
    )
    return f"{text}📈 Natija: <b>{n}/{n}</b>{extra}\n🏆 Davom eting: {keep_going}"


def share_text(campaign: ReferralCampaign) -> str:
    """Plain text that Telegram's share button sends under the link. It arrives without the
    photo, so it tells the whole story on its own."""
    mock = upcoming_mock_date(campaign)
    by = f" ({_day(mock)}gacha)" if mock else ""
    return (
        f"👆 {_headline(mock)}.{_mock_day_line(mock, html=False)}\n\n"
        f"{USTAMA_LINE}\n\n"
        f"{WHAT_YOU_GET}\n\n"
        f"🏆 {winners_heading(campaign)}{_until(campaign)}:\n"
        f"{prize_list(campaign, html=False)}\n\n"
        f"🔓 Qo'shilish uchun: yuqoridagi havolani bosing, {_channels(campaign)} obuna bo'ling "
        f"va {_count(campaign.required_invites, 'hamkasb')}ingizni taklif qiling{by}."
    )


def share_text_short(campaign: ReferralCampaign) -> str:
    """For when Telegram refuses the full share text in a button."""
    mock = upcoming_mock_date(campaign)
    on = f" {_day(mock)} kuni" if mock else ""
    return (
        f"👆 {_headline(mock)}. {BRAND}: matematika o'qituvchilari uchun{on} to'liq SAT Math "
        f"mock. {_prize_teaser(campaign, html=False)}"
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
        "<b>Sizning natijangiz</b>",
        "",
        f"{_bar(counted, n)}  <b>{counted}</b> ta hisoblangan",
    ]
    if pending:
        lines.append(f"{pending} ta taklif qilingan, lekin hali barcha kanallarga obuna emas")
    lines.append(
        f"O'rningiz: <b>#{rank}</b> ({ranked} kishi ichida)" if rank else "O'rningiz: hali yo'q"
    )
    lines.append("")
    if unlocked:
        places = len(prizes(campaign))
        lines.append(
            "🔓 Yopiq guruh ochildi. "
            + (
                "Sovg'ani yutish uchun taklif qilishda davom eting."
                if places == 1
                else f"Davom eting: eng ko'p taklif qilgan {places} kishi sovg'a yutadi."
            )
        )
    elif counted >= n:
        lines.append("🔓 Ochildi. Guruh havolasi tez orada yuboriladi.")
    else:
        lines.append(f"Yopiq guruhni ochish uchun yana {n - counted} ta taklif kerak.")
    return "\n".join(lines) + _mock_line(campaign)


def leaderboard(
    campaign: ReferralCampaign, rows: list[tuple[int, str, int]], me: tuple[int | None, int]
) -> str:
    prizes_block = f"\n\n🏆 <b>{winners_heading(campaign)}</b>\n{prize_list(campaign)}"
    if not rows:
        return "<b>Reyting</b>\n\nHali hisoblangan takliflar yo'q. Birinchi bo'ling!" + prizes_block
    lines = ["<b>Reyting</b>", ""]
    for rank, name, invites in rows:
        lines.append(f"{_place(rank - 1)} {escape(name)} · {invites}")
    my_rank, my_invites = me
    lines.append("")
    lines.append(
        f"Siz: <b>#{my_rank}</b> · {my_invites}" if my_rank else "Siz: hali reytingda yo'qsiz"
    )
    return "\n".join(lines) + prizes_block


def no_campaign() -> str:
    return (
        f"<b>{BRAND}</b>\n\n"
        "Hozir taklif tanlovi o'tkazilmayapti. Keyingisini kanallarimizda e'lon qilamiz.\n\n"
        f"Ustama haqida ma'lumot: <b>{BTN_USTAMA}</b>"
    )


def not_started(campaign: ReferralCampaign) -> str:
    when = _date(campaign.starts_at) if campaign.starts_at else "tez orada"
    return f"<b>{escape(campaign.title)}</b>\n\nTanlov {when} boshlanadi. O'shanda qayting."


def closed(campaign: ReferralCampaign) -> str:
    if campaign.finalized_at:
        return "Tanlov yakunlandi. Qatnashganingiz uchun rahmat! Natijalar saytimizda."
    return "Tanlov yopildi: yangi takliflar endi hisoblanmaydi. Natijalar tez orada e'lon qilinadi."


# ===== SAT ustama =====

# Verified facts as of October 2026: docs/sat-ustama-research.md. Re-check when the
# certificate list (Adliya vazirligi ro'yxati 3515) is amended again.
USTAMA_INFO = (
    "📘 <b>SAT ustama haqida</b>\n\n"
    "🔹 <b>Bu nima?</b>\n"
    "Davlat umumta'lim maktablarida matematika fanidan dars beradigan o'qituvchi xalqaro "
    "tan olingan sertifikatga (jumladan, Digital SAT) ega bo'lsa, unga har oy maoshiga "
    "qo'shimcha ustama to'lanadi.\n\n"
    "🔹 <b>Kim oladi?</b>\n"
    "• Yuqori sinflarda (5–11-sinflar) matematikadan dars beradigan o'qituvchilar.\n"
    "• Sertifikat aynan siz dars beradigan fan bo'yicha bo'lishi kerak (SAT uchun — "
    "matematika).\n"
    "• Boshlang'ich sinf o'qituvchilariga SAT uchun ustama to'lanmaydi.\n\n"
    "🔹 <b>Qancha ball kerak?</b>\n"
    "• Faqat Digital SAT'ning <b>Math</b> bo'limi balli hisobga olinadi (800 dan). Umumiy "
    "ball (1600 dan) inobatga olinmaydi.\n"
    "• 2026-yil 3-iyundan boshlab: Math bo'limidan kamida <b>750</b> ball.\n"
    "• 3-iyungacha 700+ ball bilan olingan sertifikat bo'yicha ustama uning muddati "
    "tugaguncha saqlanadi.\n"
    "• Masofaviy, nazoratsiz yoki rasmiy ro'yxatdan o'tmagan markazlarda olingan "
    "natijalar qabul qilinmaydi.\n\n"
    "🔹 <b>Necha foiz?</b>\n"
    "• Tarif stavkangizning <b>50 foizi</b>, har oy.\n"
    "• Bir nechta sertifikatingiz bo'lsa, ustamalar qo'shilmaydi: eng yuqorisi to'lanadi.\n"
    "• Aniq summa toifangiz va dars yuklamangizga bog'liq — maktab buxgalteriyasidan "
    "so'rang.\n\n"
    "🔹 <b>Qanday rasmiylashtiriladi?</b>\n"
    "1. Sertifikat (College Board natija hisoboti) asli va nusxasini maktabdagi mas'ul "
    "xodimga topshirasiz.\n"
    "2. Maktab rahbariyati uni vazirlikning ERP tizimiga yuklaydi.\n"
    "3. Hududiy ta'lim boshqarmasi sertifikatni 15 kun ichida tekshiradi.\n"
    "4. Tasdiqlangach, ustama belgilanadi.\n\n"
    "🔹 <b>Qancha muddat?</b>\n"
    "SAT natijasida amal qilish muddati yozilmaydi, shuning uchun ustama sertifikat "
    "olingan sanadan boshlab ko'pi bilan <b>3 yil</b> to'lanadi.\n\n"
    "🔹 <b>Huquqiy asos</b>\n"
    "• Prezidentning 2022-yil 11-maydagi PF-134-son Farmoni, 9-band.\n"
    "• Milliy va xalqaro tan olingan sertifikatlar ro'yxati (Adliya vazirligi, 3515-son, "
    "2026-yil 2-iyundagi 3515-2-son o'zgartirish bilan).\n\n"
    "ℹ️ Qoidalar o'zgarishi mumkin. Aniq ma'lumot uchun maktab rahbariyati yoki tuman "
    "(shahar) ta'lim bo'limiga murojaat qiling. Rasmiy matnlar: lex.uz"
)


# ===== Notifications =====


def invite_counted(name: str, count: int, required: int, restored: bool) -> str:
    who = escape(name)
    head = (
        f"{who} yana barcha kanallarga obuna bo'ldi"
        if restored
        else f"<b>+1 taklif</b> · {who} qo'shildi"
    )
    if count < required:
        return f"{head}\nNatija: <b>{count}/{required}</b>"
    return f"{head}\nSizda <b>{count}</b> ta taklif bor. Davom eting: eng faollar sovg'a yutadi."


def qualified(count: int) -> str:
    return (
        "🔓 <b>Ochildi!</b>\n\n"
        f"Siz {_count(count, 'taklif')}ga yetdingiz. Quyidagi tugma orqali yopiq guruhga "
        "qo'shilish so'rovini yuboring — u avtomatik tasdiqlanadi."
    )


def invite_revoked(name: str, count: int, required: int) -> str:
    return (
        f"{escape(name)} kanallarimizdan biridan chiqib ketdi, shuning uchun bu taklif endi "
        f"hisoblanmaydi.\nNatija: <b>{count}/{required}</b>"
    )


def join_approved() -> str:
    return (
        "<b>Xush kelibsiz!</b> Siz yopiq guruhga qo'shildingiz. "
        "Mock imtihonga kirish kodi o'sha yerda e'lon qilinadi."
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
        return (
            "Yopiq guruhga qo'shilish uchun avval ushbu botni ishga tushiring va "
            "hamkasblaringizni taklif qiling."
        )
    if subscribed is False:
        if not missing:
            return (
                "So'rovingiz rad etildi: barcha kanallarimizga qayta obuna bo'ling, so'ng "
                "yana so'rov yuboring."
            )
        links = "\n".join(
            f'• <a href="{escape(c.join_url)}">{escape(c.title)}</a>' for c in missing
        )
        which = "ushbu kanalga" if len(missing) == 1 else "ushbu kanallarga"
        return (
            f"So'rovingiz rad etildi. Avval {which} obuna bo'ling, so'ng yana so'rov "
            f"yuboring:\n{links}"
        )
    return (
        f"So'rovingiz rad etildi: sizda {counted}/{required} ta hisoblangan taklif bor. "
        f"Qo'shilish uchun {required} taga yeting."
    )


def blocked_from_challenge() -> str:
    return "Ushbu tanlovdagi ishtirokingiz to'xtatilgan. Agar bu xato bo'lsa, biz bilan bog'laning."


# ===== Admins (TELEGRAM_ADMIN_IDS) =====


def admin_no_campaign() -> str:
    return "Faol tanlov yo'q."


def admin_stats(campaign: ReferralCampaign, s: dict[str, int]) -> str:
    lines = [
        f"<b>{escape(campaign.title)}</b>",
        "",
        f"Ishtirokchilar: {s['participants']}",
        f"Obuna bo'lganlar: {s['subscribed']}",
        f"Hisoblangan takliflar: {s['counted']} · kutilmoqda {s['pending']} · "
        f"bekor qilingan {s['revoked']}",
        f"{campaign.required_invites}+ taklifga yetganlar: {s['qualified']}",
        f"Botni bloklaganlar: {s['blocked']} · chetlatilganlar {s['disqualified']}",
    ]
    if campaign.last_recheck_at:
        lines.append(f"Oxirgi qayta tekshiruv: {_date(as_utc(campaign.last_recheck_at))}")
    return "\n".join(lines)


def admin_finalized() -> str:
    return "Bu tanlov yakunlangan, natijalari muzlatilgan."


def admin_recheck_aborted(reason: str) -> str:
    return f"Qayta tekshiruv to'xtatildi, hech narsa o'zgarmadi.\n{escape(reason)}"


def admin_recheck_done(checked: int, kept: int, revoked: int) -> str:
    return (
        f"Qayta tekshiruv tugadi: {checked} ta tekshirildi, {kept} ta qoldi, "
        f"{revoked} ta bekor qilindi."
    )


def admin_recheck_started() -> str:
    return "Qayta tekshiruv boshlandi. Tugagach, sizga xabar beraman."


def admin_job_running() -> str:
    return "Qayta tekshiruv yoki yakunlash allaqachon ishlayapti."


# ===== Setup (sent to TELEGRAM_ADMIN_IDS) =====

_CHAT_KINDS = {"channel": "kanal", "supergroup": "guruh", "group": "oddiy guruh"}


def chat_added(title: str, kind: str, chat_id: int, is_admin: bool, can_invite: bool) -> str:
    """The bot was added to (or promoted in) a group or channel."""
    lines = [
        f"Men endi <b>{escape(title)}</b> ({_CHAT_KINDS.get(kind, kind)}) a'zosiman.",
        f"Chat ID: <code>{chat_id}</code>",
        "",
    ]
    if kind == "group":
        lines.append(
            "Bu oddiy guruh, u yopiq guruh bo'la olmaydi. Masalan, «Yangi a'zolar uchun chat "
            "tarixi»ni «Ko'rinadigan» qilsangiz, Telegram uni superguruhga aylantiradi. Shunda "
            "chat ID o'zgaradi va men sizga yangisini yuboraman."
        )
    elif not is_admin:
        lines.append(
            "Men bu yerda hali admin emasman. A'zolarni tekshira olishim uchun meni admin qiling."
        )
    elif kind == "supergroup" and not can_invite:
        lines.append(
            "Buni yopiq guruh sifatida ishlatish uchun menga havola orqali taklif qilish "
            "huquqini ham bering."
        )
    elif kind == "channel":
        lines.append(
            "Uni saytdagi Admin → Marketing → Referrals bo'limiga @username orqali, yopiq "
            "bo'lsa shu chat ID orqali qo'shing."
        )
    else:
        lines.append("Bu chat ID ni saytdagi Admin → Marketing → Referrals bo'limiga kiriting.")
    return "\n".join(lines)


def chat_removed(title: str, chat_id: int) -> str:
    return (
        f"Meni <b>{escape(title)}</b> (<code>{chat_id}</code>) dan chiqarishdi.\n"
        "Agar bu tanlov kanallaridan biri yoki yopiq guruhi bo'lsa, meni qayta admin qilib "
        "qo'shing."
    )


def chat_upgraded(title: str, old_id: int, new_id: int) -> str:
    return (
        f"<b>{escape(title)}</b> superguruhga aylantirildi, shuning uchun chat ID o'zgardi.\n"
        f"Yangi chat ID: <code>{new_id}</code> (avval <code>{old_id}</code> edi)"
    )


def chat_id_reply(chat_id: int) -> str:
    return f"Chat ID: <code>{chat_id}</code>"


def your_id(user_id: int) -> str:
    return f"Sizning Telegram ID raqamingiz: <code>{user_id}</code>"
