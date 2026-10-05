"""
Tests for the Telegram referral campaign: invite rules, re-check, leaderboard and the API.

Telegram is replaced by FakeBot, a map of (chat_id, user_id) -> member status.
"""

import asyncio
import csv
import io
import re
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.v1.endpoints import referrals as referral_endpoints
from app.core.config import Settings
from app.core.telegram import TelegramNotConfiguredError
from app.models.referral import (
    REFERRAL_COUNTED,
    REFERRAL_PENDING,
    REFERRAL_REVOKED,
    ReferralCampaign,
    ReferralChannel,
)
from app.services import referral_jobs
from app.services import referral_service as svc
from tests.conftest import FrozenClock, auth_headers

CH1 = -1001000000001
CH2 = -1001000000002
CH3 = -1001000000003
GROUP = -1001000000099
BOT_ID = 999


class FakeBot:
    id = BOT_ID

    def __init__(self):
        self.members: dict[tuple[int, int], str] = {}
        self.broken: set[int] = set()
        self.chats: dict[str, SimpleNamespace] = {}
        self.sent: list[tuple[int, str]] = []

    def set(self, chat_id: int, user_id: int, status: str) -> None:
        self.members[(chat_id, user_id)] = status

    def join_all(self, user_id: int, *chats: int) -> None:
        for chat in chats or (CH1, CH2):
            self.set(chat, user_id, "member")

    async def get_chat_member(self, chat_id, user_id):
        if chat_id in self.broken:
            raise TelegramBadRequest(method=None, message="Bad Request: chat not found")
        status = self.members.get((chat_id, user_id), "left")
        if status == "unknown":
            raise TelegramBadRequest(method=None, message="Bad Request: user not found")
        # "restricted_member" = restricted but still in the chat
        return SimpleNamespace(
            status="restricted" if status == "restricted_member" else status,
            is_member=status == "restricted_member",
            can_invite_users=True,
        )

    async def get_chat(self, chat_id):
        chat = self.chats.get(str(chat_id))
        if chat is None:
            raise TelegramBadRequest(method=None, message="Bad Request: chat not found")
        return chat

    async def create_chat_invite_link(self, chat_id, name=None, creates_join_request=None, **kw):
        return SimpleNamespace(invite_link=f"https://t.me/+fake{abs(chat_id)}")

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))


def at(minutes: int) -> datetime:
    """A fixed point in time inside the campaign window."""
    return datetime(2026, 9, 25, 12, 0, tzinfo=UTC) + timedelta(minutes=minutes)


@pytest.fixture(autouse=True)
def no_redis(monkeypatch):
    """Behave as if Redis is down: every cache/lock falls back to in-process state."""

    def _down():
        raise ConnectionError("redis is down")

    monkeypatch.setattr(referral_endpoints, "get_redis", _down)
    monkeypatch.setattr(referral_jobs, "get_redis", _down)
    referral_jobs._local_state.clear()
    referral_jobs._local_locks.clear()
    referral_jobs._running.clear()


@pytest_asyncio.fixture
async def session(db_session: AsyncSession) -> AsyncSession:
    # Production sessions don't autoflush; make the tests just as strict
    db_session.sync_session.autoflush = False
    return db_session


@pytest.fixture
def bot() -> FakeBot:
    fake = FakeBot()
    for chat in (CH1, CH2, GROUP):
        fake.set(chat, BOT_ID, "administrator")
    return fake


@pytest_asyncio.fixture
async def campaign(session: AsyncSession) -> ReferralCampaign:
    # Created, with its channels, before anything in the tests happens: an invite is held
    # only to the channels that existed when it counted, and the tests count invites at
    # `at(...)`, days before the real clock's "now"
    added = at(-48 * 60)
    c = ReferralCampaign(
        title="Invite Challenge",
        created_at=added,
        is_active=True,
        starts_at=at(-24 * 60),
        ends_at=at(365 * 24 * 60),  # tests on the real clock need it running
        required_invites=5,
        prize_text="a free SAT seat ($111)",
        private_group_chat_id=GROUP,
        private_group_invite_link="https://t.me/+group",
    )
    c.channels = [
        ReferralChannel(
            chat_id=CH1, title="SAT VALLEY", join_url="https://t.me/satvalley", created_at=added
        ),
        ReferralChannel(
            chat_id=CH2,
            title="SAT News",
            join_url="https://t.me/satnews",
            sort_order=1,
            created_at=added,
        ),
    ]
    session.add(c)
    await session.commit()
    return await svc.get_campaign(session, c.id)


async def start(session, campaign, tg_id, payload=None, first="User", last=None, now=None):
    profile = svc.TgProfile(tg_id=tg_id, first_name=f"{first}{tg_id}", last_name=last)
    user, _ = await svc.register_start(session, profile, payload, campaign, now=now or at(0))
    return user


async def invite(session, bot, campaign, referrer, tg_id, now=None):
    """A new user starts through `referrer`'s link and joins every channel."""
    user = await start(session, campaign, tg_id, referrer.ref_code, now=now)
    bot.join_all(tg_id)
    notices = await svc.confirm_subscription(session, user, campaign, now=now or at(0))
    return user, notices


@pytest.fixture(autouse=True)
def card_photo(tmp_path, monkeypatch):
    """A stand-in for the teacher photo the invite post is sent with (the repo may not ship
    one: the post is plain text then)."""
    from app.bot import flow

    photo = tmp_path / "teacher.jpg"
    photo.write_bytes(b"jpg")
    monkeypatch.setattr(flow, "PHOTO_PATH", photo)
    return photo


@pytest.fixture
def clock(monkeypatch) -> FrozenClock:
    """The referral service's clock (`svc.utcnow`), stopped where the test puts it."""
    frozen = FrozenClock()
    monkeypatch.setattr(svc, "utcnow", frozen)
    return frozen


def noon(day: date) -> datetime:
    """Noon in Tashkent (UTC+5) on `day`."""
    return datetime(day.year, day.month, day.day, 7, tzinfo=UTC)


def text_campaign(channels: int = 3, **fields) -> ReferralCampaign:
    """An unsaved campaign, for the texts alone. Column defaults only apply on insert, so
    the ones the texts read are set here."""
    fields.setdefault("required_invites", 5)
    c = ReferralCampaign(title="Invite Challenge", is_active=True, **fields)
    c.channels = [
        ReferralChannel(chat_id=CH1 - i, title=f"Channel {i}", join_url="", is_active=True)
        for i in range(channels)
    ]
    return c


# ===== Invite rules =====


class TestInviteRules:
    async def test_first_start_through_link_is_pending(self, session, campaign):
        alice = await start(session, campaign, 1)
        bob = await start(session, campaign, 2, alice.ref_code)
        assert bob.referred_by_id == alice.id
        assert bob.referral_status == REFERRAL_PENDING
        assert bob.campaign_id == campaign.id
        assert alice.referred_by_id is None

    async def test_repeat_start_never_reattributes(self, session, campaign):
        alice = await start(session, campaign, 1)
        carol = await start(session, campaign, 3)
        bob = await start(session, campaign, 2, alice.ref_code)
        bob_again = await start(session, campaign, 2, carol.ref_code)
        assert bob_again.id == bob.id
        assert bob_again.referred_by_id == alice.id

        # An existing user opening their own link doesn't refer themselves
        alice_again = await start(session, campaign, 1, alice.ref_code)
        assert alice_again.referred_by_id is None

    async def test_unknown_or_malformed_payload_is_ignored(self, session, campaign):
        bob = await start(session, campaign, 2, "zzzzzzzz")
        carol = await start(session, campaign, 3, "<script>")
        assert bob.referred_by_id is None and bob.referral_status is None
        assert carol.referred_by_id is None

    async def test_confirm_twice_counts_once(self, session, bot, campaign):
        alice = await start(session, campaign, 1)
        bob, notices = await invite(session, bot, campaign, alice, 2)
        again = await svc.confirm_subscription(session, bob, campaign, now=at(5))

        assert bob.referral_status == REFERRAL_COUNTED
        assert await svc.invite_count(session, campaign.id, alice.id) == 1
        assert [n.kind for n in notices] == ["invite_counted"]
        assert notices[0].tg_id == alice.tg_id
        assert notices[0].params["name"] == "User2"
        assert again == []

    async def test_missing_channel_gives_no_credit(self, session, bot, campaign):
        alice = await start(session, campaign, 1)
        bob = await start(session, campaign, 2, alice.ref_code)
        bot.join_all(2, CH1)

        ok, missing = await svc.check_membership(bot, 2, svc.active_channels(campaign))
        assert not ok and [c.chat_id for c in missing] == [CH2]
        assert await svc.handle_member_joined(session, bot, campaign, 2) == []
        assert bob.referral_status == REFERRAL_PENDING
        assert await svc.invite_count(session, campaign.id, alice.id) == 0

    async def test_joining_last_channel_counts_without_button(self, session, bot, campaign):
        alice = await start(session, campaign, 1)
        bob = await start(session, campaign, 2, alice.ref_code)
        bot.join_all(2)
        notices = await svc.handle_member_joined(session, bot, campaign, 2)

        assert bob.referral_status == REFERRAL_COUNTED
        assert {n.kind for n in notices} == {"invite_counted", "subscription_confirmed"}
        assert next(n for n in notices if n.kind == "subscription_confirmed").tg_id == 2

    async def test_leave_revokes_and_rejoin_restores_with_new_time(self, session, bot, campaign):
        alice = await start(session, campaign, 1)
        bob, _ = await invite(session, bot, campaign, alice, 2, now=at(0))
        first_counted_at = bob.counted_at

        bot.set(CH2, 2, "left")
        left = await svc.handle_member_left(session, bot, campaign, 2, now=at(10))
        assert bob.referral_status == REFERRAL_REVOKED
        assert [n.kind for n in left] == ["invite_revoked"]
        assert left[0].params["count"] == 0

        bot.set(CH2, 2, "member")
        back = await svc.handle_member_joined(session, bot, campaign, 2, now=at(20))
        assert bob.referral_status == REFERRAL_COUNTED
        assert bob.counted_at == at(20) and bob.counted_at > first_counted_at
        assert bob.revoked_at is None
        assert back[0].kind == "invite_counted" and back[0].params["restored"] is True
        # Restoring isn't a first-time confirmation
        assert all(n.kind != "subscription_confirmed" for n in back)

    async def test_leave_handled_after_a_quick_rejoin_keeps_the_invite(
        self, session, bot, campaign
    ):
        alice = await start(session, campaign, 1)
        bob, _ = await invite(session, bot, campaign, alice, 2)
        # Bob left and came straight back; the join update was handled first
        assert await svc.handle_member_joined(session, bot, campaign, 2, now=at(10)) == []
        assert await svc.handle_member_left(session, bot, campaign, 2, now=at(11)) == []
        assert bob.referral_status == REFERRAL_COUNTED

    async def test_leave_revokes_when_membership_cant_be_checked(self, session, bot, campaign):
        alice = await start(session, campaign, 1)
        bob, _ = await invite(session, bot, campaign, alice, 2)
        bot.broken.add(CH1)
        left = await svc.handle_member_left(session, bot, campaign, 2, now=at(10))
        assert bob.referral_status == REFERRAL_REVOKED
        assert [n.kind for n in left] == ["invite_revoked"]

    async def test_no_new_credit_after_the_end(self, session, bot, campaign):
        alice = await start(session, campaign, 1)
        bob = await start(session, campaign, 2, alice.ref_code)
        after_end = campaign.ends_at + timedelta(minutes=1)

        bot.join_all(2)
        assert await svc.confirm_subscription(session, bob, campaign, now=after_end) == []
        assert bob.referral_status == REFERRAL_PENDING

        late = await start(session, campaign, 3, alice.ref_code, now=after_end)
        assert late.referred_by_id is None

    async def test_rejoin_after_the_end_restores(self, session, bot, campaign):
        # The credit was earned during the campaign; it only stops counting while they're out
        alice = await start(session, campaign, 1)
        bob, _ = await invite(session, bot, campaign, alice, 2)
        bot.set(CH2, 2, "left")
        await svc.handle_member_left(session, bot, campaign, 2, now=at(10))

        after_end = campaign.ends_at + timedelta(minutes=1)
        bot.set(CH2, 2, "member")
        back = await svc.handle_member_joined(session, bot, campaign, 2, now=after_end)
        assert bob.referral_status == REFERRAL_COUNTED
        assert back[0].params["restored"] is True

    async def test_no_attribution_before_the_start(self, session, campaign):
        alice = await start(session, campaign, 1)
        early = await start(
            session, campaign, 2, alice.ref_code, now=campaign.starts_at - timedelta(minutes=1)
        )
        assert early.referred_by_id is None

    async def test_inactive_or_finalized_campaign_gives_no_credit(self, session, bot, campaign):
        alice = await start(session, campaign, 1)
        bob = await start(session, campaign, 2, alice.ref_code)
        bot.join_all(2)
        campaign.finalized_at = at(1)
        assert await svc.confirm_subscription(session, bob, campaign, now=at(2)) == []
        assert bob.referral_status == REFERRAL_PENDING
        # And a finalized campaign no longer revokes
        campaign.finalized_at = None
        await svc.confirm_subscription(session, bob, campaign, now=at(3))
        campaign.finalized_at = at(4)
        assert await svc.handle_member_left(session, bot, campaign, 2) == []
        assert bob.referral_status == REFERRAL_COUNTED

    async def test_qualified_notice_is_sent_once(self, session, bot, campaign):
        alice = await start(session, campaign, 1)
        kinds = []
        for tg_id in range(10, 16):
            _, notices = await invite(session, bot, campaign, alice, tg_id)
            kinds.append([n.kind for n in notices])

        assert kinds[:4] == [["invite_counted"]] * 4
        assert kinds[4] == ["invite_counted", "qualified"]
        assert kinds[5] == ["invite_counted"]
        assert alice.group_access_granted_at is not None
        assert await svc.is_qualified(session, campaign, alice)

    async def test_disqualified_referrer_is_not_notified(self, session, bot, campaign):
        alice = await start(session, campaign, 1)
        alice.is_disqualified = True
        _, notices = await invite(session, bot, campaign, alice, 2)
        assert notices == []
        assert not await svc.is_qualified(session, campaign, alice)

    async def test_user_from_another_campaign_is_not_credited(self, session, bot, campaign):
        alice = await start(session, campaign, 1)
        bob = await start(session, campaign, 2, alice.ref_code)
        bob.campaign_id = None  # e.g. joined during an earlier campaign
        bot.join_all(2)
        assert await svc.confirm_subscription(session, bob, campaign, now=at(1)) == []
        assert bob.referral_status == REFERRAL_PENDING


class TestMembership:
    async def test_statuses(self, bot):
        channels = [SimpleNamespace(chat_id=CH1)]
        for status, expected in [
            ("creator", True),
            ("administrator", True),
            ("member", True),
            ("restricted_member", True),  # FakeBot: restricted with is_member=True
            ("restricted", False),
            ("left", False),
            ("kicked", False),
            ("unknown", False),  # "user not found" means not a member
        ]:
            bot.set(CH1, 7, status)
            ok, _ = await svc.check_membership(bot, 7, channels)
            assert ok is expected, status

    async def test_restricted_member_counts(self):
        member = SimpleNamespace(status="restricted", is_member=True)
        assert svc.is_member_status(member)

    async def test_broken_channel_raises(self, bot):
        bot.broken.add(CH1)
        with pytest.raises(svc.ChannelCheckError):
            await svc.check_membership(bot, 7, [SimpleNamespace(chat_id=CH1)])

    async def test_group_campaign_outlives_deactivation(self, session, campaign):
        # Qualified users still get into the group after the campaign is paused
        campaign.is_active = False
        await session.commit()
        assert (await svc.get_group_campaign(session, GROUP)).id == campaign.id
        assert await svc.get_group_campaign(session, -1001000000077) is None


# ===== Leaderboard =====


class TestLeaderboard:
    async def test_order_and_tie_break(self, session, bot, campaign):
        alice = await start(session, campaign, 1, first="Alice")
        bob = await start(session, campaign, 2, first="Bob")
        carol = await start(session, campaign, 3, first="Carol")
        # Alice reaches 2 before Bob does; Carol has 3
        await invite(session, bot, campaign, alice, 10, now=at(1))
        await invite(session, bot, campaign, bob, 20, now=at(2))
        await invite(session, bot, campaign, alice, 11, now=at(3))
        await invite(session, bot, campaign, bob, 21, now=at(4))
        for i, tg_id in enumerate((30, 31, 32)):
            await invite(session, bot, campaign, carol, tg_id, now=at(5 + i))

        rows = await svc.leaderboard(session, campaign.id)
        assert [(r.rank, r.user.id, r.invites) for r in rows] == [
            (1, carol.id, 3),
            (2, alice.id, 2),
            (3, bob.id, 2),
        ]
        assert await svc.rank_of(session, campaign.id, bob.id) == (3, 3)
        assert await svc.rank_of(session, campaign.id, alice.id) == (2, 3)
        nobody = await start(session, campaign, 4)
        assert await svc.rank_of(session, campaign.id, nobody.id) == (None, 3)

    async def test_revoked_and_pending_dont_count(self, session, bot, campaign):
        alice = await start(session, campaign, 1)
        await invite(session, bot, campaign, alice, 10)
        await invite(session, bot, campaign, alice, 11)
        await start(session, campaign, 12, alice.ref_code)  # pending
        bot.set(CH1, 11, "left")
        await svc.handle_member_left(session, bot, campaign, 11)

        counts = await svc.invite_counts(session, campaign.id, alice.id)
        assert counts == {REFERRAL_COUNTED: 1, REFERRAL_PENDING: 1, REFERRAL_REVOKED: 1}
        rows = await svc.leaderboard(session, campaign.id)
        assert [(r.user.id, r.invites) for r in rows] == [(alice.id, 1)]

    async def test_disqualified_excluded(self, session, bot, campaign):
        alice = await start(session, campaign, 1)
        bob = await start(session, campaign, 2)
        await invite(session, bot, campaign, alice, 10)
        await invite(session, bot, campaign, bob, 20)
        alice.is_disqualified = True
        await session.flush()

        rows = await svc.leaderboard(session, campaign.id)
        assert [r.user.id for r in rows] == [bob.id]
        assert await svc.rank_of(session, campaign.id, alice.id) == (None, 1)

    def test_mask_name(self):
        assert svc.mask_name("Azizbek", "Mirzayev") == "Azizbek M."
        assert svc.mask_name("Azizbek", None) == "Azizbek"
        assert svc.mask_name("Ali Vali", None) == "Ali V."
        assert svc.mask_name(None, None) == "Ishtirokchi"
        assert svc.mask_name("  ", "") == "Ishtirokchi"
        assert svc.mask_name("Sam", "😀") == "Sam"
        assert len(svc.mask_name("X" * 100, None)) == 20


# ===== Re-check and finalize =====


class TestRecheck:
    async def _three_counted(self, session, bot, campaign):
        alice = await start(session, campaign, 1)
        for tg_id in (10, 11, 12):
            await invite(session, bot, campaign, alice, tg_id)
        return alice

    async def test_revokes_leavers(self, session, bot, campaign):
        alice = await self._three_counted(session, bot, campaign)
        bot.set(CH1, 11, "left")
        progress = []

        async def on_progress(checked, total):
            progress.append((checked, total))

        stats = await svc.recheck_campaign(session, bot, campaign, progress=on_progress, delay=0)
        assert not stats["aborted"]
        assert (stats["checked"], stats["kept"], stats["revoked"]) == (3, 2, 1)
        assert progress[-1] == (3, 3)
        assert await svc.invite_count(session, campaign.id, alice.id) == 2
        assert campaign.last_recheck_at is not None
        assert campaign.last_recheck_stats["revoked"] == 1

    async def test_aborts_when_bot_lost_admin(self, session, bot, campaign):
        alice = await self._three_counted(session, bot, campaign)
        bot.set(CH2, BOT_ID, "member")
        bot.set(CH1, 11, "left")

        stats = await svc.recheck_campaign(session, bot, campaign, delay=0)
        assert stats["aborted"] and "SAT News" in stats["reason"]
        assert await svc.invite_count(session, campaign.id, alice.id) == 3

    async def test_aborts_on_channel_error_mid_sweep(self, session, bot, campaign):
        alice = await self._three_counted(session, bot, campaign)
        bot.set(CH1, 10, "left")
        real = bot.get_chat_member

        async def flaky(chat_id, user_id):
            if user_id == 12:
                raise TelegramBadRequest(method=None, message="Bad Request: chat not found")
            return await real(chat_id, user_id)

        bot.get_chat_member = flaky
        stats = await svc.recheck_campaign(session, bot, campaign, delay=0)
        assert stats["aborted"]
        assert await svc.invite_count(session, campaign.id, alice.id) == 3

    async def test_circuit_breaker(self, session, bot, campaign):
        alice = await self._three_counted(session, bot, campaign)
        bot.set(CH1, 10, "left")
        bot.set(CH1, 11, "left")

        stats = await svc.recheck_campaign(
            session, bot, campaign, delay=0, max_revoke_ratio=0.3, min_sample=3
        )
        assert stats["aborted"] and "would be revoked" in stats["reason"]
        assert await svc.invite_count(session, campaign.id, alice.id) == 3

    async def test_finalized_campaign_is_frozen(self, session, bot, campaign):
        alice = await self._three_counted(session, bot, campaign)
        bot.set(CH1, 11, "left")
        campaign.finalized_at = at(100)

        stats = await svc.recheck_campaign(session, bot, campaign, delay=0)
        assert stats["aborted"] and "finalized" in stats["reason"]
        assert await svc.invite_count(session, campaign.id, alice.id) == 3

    async def test_skips_invite_restored_during_the_sweep(self, session, bot, campaign):
        alice = await self._three_counted(session, bot, campaign)
        bot.set(CH1, 11, "left")

        async def on_progress(checked, total):
            if checked == total:
                # 11 was seen missing, then left and came back before the sweep saved
                await svc.handle_member_left(session, bot, campaign, 11, now=at(50))
                bot.set(CH1, 11, "member")
                await svc.handle_member_joined(session, bot, campaign, 11, now=at(60))

        stats = await svc.recheck_campaign(session, bot, campaign, progress=on_progress, delay=0)
        assert not stats["aborted"]
        assert (stats["revoked"], stats["kept"]) == (0, 3)
        assert await svc.invite_count(session, campaign.id, alice.id) == 3

    async def test_keeps_invite_when_final_check_fails(self, session, bot, campaign):
        alice = await self._three_counted(session, bot, campaign)
        bot.set(CH1, 11, "left")

        async def on_progress(checked, total):
            if checked == total:
                bot.broken.add(CH1)  # Telegram fails before 11 is re-checked under the lock

        stats = await svc.recheck_campaign(session, bot, campaign, progress=on_progress, delay=0)
        assert not stats["aborted"]
        assert (stats["revoked"], stats["kept"]) == (0, 3)
        assert await svc.invite_count(session, campaign.id, alice.id) == 3

    async def test_finalize_skips_top_inviter_who_left(self, session, bot, campaign):
        alice = await start(session, campaign, 1)
        bob = await start(session, campaign, 2)
        bot.join_all(1)
        bot.join_all(2)
        for tg_id in (10, 11, 12):
            await invite(session, bot, campaign, alice, tg_id)
        for tg_id in (20, 21):
            await invite(session, bot, campaign, bob, tg_id)
        bot.set(CH1, 1, "left")  # Alice herself left a channel

        stats = await svc.finalize_campaign(session, bot, campaign, delay=0)
        assert not stats["aborted"]
        assert campaign.winner_tg_user_id == bob.id
        assert campaign.finalized_at is not None

    async def test_finalize_does_nothing_when_recheck_aborts(self, session, bot, campaign):
        await self._three_counted(session, bot, campaign)
        bot.broken.add(CH1)
        stats = await svc.finalize_campaign(session, bot, campaign, delay=0)
        assert stats["aborted"]
        assert campaign.finalized_at is None and campaign.winner_tg_user_id is None
        assert campaign.podium is None

    async def test_finalize_freezes_one_winner_per_prize(self, session, bot, campaign):
        campaign.prize_text = "Free SAT seat ($111)\nDesmos Bootcamp + Telegram Premium\nTelegram"
        alice, bob, cara, dan = [await start(session, campaign, tg_id) for tg_id in (1, 2, 3, 4)]
        for tg_id in (1, 2, 3, 4):
            bot.join_all(tg_id)
        for first_invitee, referrer, n in (
            (10, alice, 4),
            (20, bob, 3),
            (30, cara, 2),
            (40, dan, 1),
        ):
            for k in range(n):
                await invite(session, bot, campaign, referrer, first_invitee + k)
        bot.set(CH1, 2, "left")  # Bob, 2nd on the board, left a channel

        stats = await svc.finalize_campaign(session, bot, campaign, delay=0)
        assert not stats["aborted"]
        assert [(p["place"], p["tg_user_id"], p["invites"]) for p in campaign.podium] == [
            (1, alice.id, 4),
            (2, cara.id, 2),
            (3, dan.id, 1),
        ]
        assert campaign.podium[1]["prize"] == "Desmos Bootcamp + Telegram Premium"
        assert campaign.winner_tg_user_id == alice.id


class TestChannelAddedLater:
    """A channel added mid-campaign binds what happens after it was added, never the credit
    already earned under the old list."""

    @staticmethod
    async def add_channel(session, bot, campaign, when):
        bot.set(CH3, BOT_ID, "administrator")
        campaign.channels.append(
            ReferralChannel(
                chat_id=CH3,
                title="SAT Math",
                join_url="https://t.me/satmath",
                sort_order=2,
                created_at=when,
            )
        )
        await session.flush()

    async def test_recheck_spares_invites_counted_before_it(self, session, bot, campaign):
        alice = await start(session, campaign, 1)
        early, _ = await invite(session, bot, campaign, alice, 10)  # counted at at(0)
        await self.add_channel(session, bot, campaign, at(30))
        # Counted after the channel was added, then left it while the bot was down
        late, _ = await invite(session, bot, campaign, alice, 11, now=at(60))

        stats = await svc.recheck_campaign(session, bot, campaign, delay=0)
        assert not stats["aborted"]
        assert (stats["kept"], stats["revoked"]) == (1, 1)
        assert early.referral_status == REFERRAL_COUNTED
        assert late.referral_status == REFERRAL_REVOKED

    async def test_leaving_it_keeps_an_older_invite(self, session, bot, campaign):
        alice = await start(session, campaign, 1)
        bob, _ = await invite(session, bot, campaign, alice, 10)
        await self.add_channel(session, bot, campaign, at(30))
        bot.join_all(10, CH3)

        bot.set(CH3, 10, "left")
        assert await svc.handle_member_left(session, bot, campaign, 10, now=at(90)) == []
        assert bob.referral_status == REFERRAL_COUNTED

        # Leaving a channel the invite counted under still revokes it
        bot.set(CH1, 10, "left")
        notices = await svc.handle_member_left(session, bot, campaign, 10, now=at(91))
        assert [n.kind for n in notices] == ["invite_revoked"]
        assert bob.referral_status == REFERRAL_REVOKED

    async def test_restoring_or_counting_needs_it(self, session, bot, campaign):
        alice = await start(session, campaign, 1)
        bob, _ = await invite(session, bot, campaign, alice, 10)
        await self.add_channel(session, bot, campaign, at(30))
        bot.set(CH1, 10, "left")
        await svc.handle_member_left(session, bot, campaign, 10, now=at(40))
        carol = await start(session, campaign, 11, alice.ref_code, now=at(50))
        bot.join_all(11)

        bot.set(CH1, 10, "member")
        assert await svc.handle_member_joined(session, bot, campaign, 10, now=at(60)) == []
        assert await svc.handle_member_joined(session, bot, campaign, 11, now=at(60)) == []
        assert bob.referral_status == REFERRAL_REVOKED
        assert carol.referral_status == REFERRAL_PENDING

        bot.join_all(10, CH3)
        bot.join_all(11, CH3)
        await svc.handle_member_joined(session, bot, campaign, 10, now=at(70))
        await svc.handle_member_joined(session, bot, campaign, 11, now=at(70))
        assert bob.referral_status == carol.referral_status == REFERRAL_COUNTED

        # Restored after the channel was added, so now bound to it as well
        bot.set(CH3, 10, "left")
        notices = await svc.handle_member_left(session, bot, campaign, 10, now=at(80))
        assert [n.kind for n in notices] == ["invite_revoked"]

    async def test_podium_holds_inviters_to_the_channels_of_their_time(
        self, session, bot, campaign
    ):
        campaign.prize_text = "Free SAT seat\nDesmos Bootcamp"
        early, late, third = [await start(session, campaign, tg_id) for tg_id in (1, 2, 3)]
        for tg_id in (1, 2, 3):
            bot.join_all(tg_id)
        await svc.confirm_subscription(session, early, campaign, now=at(0))
        await self.add_channel(session, bot, campaign, at(30))
        bot.join_all(3, CH3)
        # `late` was in every channel when verified, then left the new one
        for user in (late, third):
            await svc.confirm_subscription(session, user, campaign, now=at(60))
        for referrer, first_invitee, n in ((late, 20, 3), (early, 10, 2), (third, 30, 1)):
            for k in range(n):
                await invite(session, bot, campaign, referrer, first_invitee + k, now=at(70 + k))
                bot.join_all(first_invitee + k, CH3)

        stats = await svc.finalize_campaign(session, bot, campaign, delay=0)
        assert not stats["aborted"] and stats["revoked"] == 0
        assert [(p["place"], p["tg_user_id"]) for p in campaign.podium] == [
            (1, early.id),
            (2, third.id),
        ]

    async def test_podium_holds_an_earlier_campaigns_inviter_to_every_channel(
        self, session, bot, campaign
    ):
        veteran, newcomer = [await start(session, campaign, tg_id) for tg_id in (1, 2)]
        # Verified for an earlier campaign after this one was drafted but before it had any
        # channel, and in none of them now
        campaign.created_at = at(-96 * 60)
        veteran.subscribed_verified_at = at(-72 * 60)
        bot.join_all(2)
        await svc.confirm_subscription(session, newcomer, campaign, now=at(0))
        for referrer, first_invitee, n in ((veteran, 10, 2), (newcomer, 20, 1)):
            for k in range(n):
                await invite(session, bot, campaign, referrer, first_invitee + k, now=at(10 + k))

        stats = await svc.finalize_campaign(session, bot, campaign, delay=0)
        assert not stats["aborted"]
        assert [p["tg_user_id"] for p in campaign.podium] == [newcomer.id]

    async def test_join_request_names_the_channel_to_join(self, session, bot, campaign):
        from app.bot.handlers import membership

        alice = await start(session, campaign, 1)
        bot.join_all(1)
        await svc.confirm_subscription(session, alice, campaign, now=at(0))
        for tg_id in range(10, 15):
            await invite(session, bot, campaign, alice, tg_id)
        await self.add_channel(session, bot, campaign, at(30))
        answers = []

        async def approve():
            answers.append("approved")

        async def decline():
            answers.append("declined")

        req = SimpleNamespace(
            chat=SimpleNamespace(id=GROUP),
            from_user=SimpleNamespace(id=1),
            user_chat_id=1,
            approve=approve,
            decline=decline,
        )
        await membership.on_join_request(req, bot, session)
        assert answers == ["declined"]
        assert bot.sent[-1][0] == 1
        assert '<a href="https://t.me/satmath">SAT Math</a>' in bot.sent[-1][1]
        assert "SAT VALLEY" not in bot.sent[-1][1]  # only the missing one

        bot.join_all(1, CH3)
        await membership.on_join_request(req, bot, session)
        assert answers == ["declined", "approved"]
        assert alice.group_joined_at is not None

    def test_declined_text_lists_the_missing_channels(self):
        from app.bot import texts

        odd = ReferralChannel(chat_id=CH3, title="Math <&>", join_url="https://t.me/m?a=1&b=2")
        plain = ReferralChannel(chat_id=CH1, title="SAT VALLEY", join_url="https://t.me/satvalley")

        one = texts.join_declined(5, 5, False, known=True, missing=[odd])
        TestInviteCard.html_ok(one)
        assert "Avval ushbu kanalga obuna" in one
        assert '<a href="https://t.me/m?a=1&amp;b=2">Math &lt;&amp;&gt;</a>' in one

        two = texts.join_declined(5, 5, False, known=True, missing=[odd, plain])
        TestInviteCard.html_ok(two)
        assert "Avval ushbu kanallarga obuna" in two and two.count("<a href=") == 2

        assert "barcha kanallarimizga qayta obuna" in texts.join_declined(5, 5, False, known=True)
        assert "3/5 ta hisoblangan taklif" in texts.join_declined(3, 5, None, known=True)


class TestPrizesAndMockDate:
    def test_one_prize_per_line_in_order(self):
        campaign = ReferralCampaign(
            prize_text="1) Free SAT seat ($111)\n\n2. Bootcamp\n- Premium\n🥇 Book\n2.5 hours\n"
        )
        assert svc.prizes(campaign) == [
            "Free SAT seat ($111)",
            "Bootcamp",
            "Premium",
            "Book",
            "2.5 hours",
        ]

    def test_defaults_without_prize_text(self):
        assert svc.prizes(ReferralCampaign(prize_text=None)) == list(svc.DEFAULT_PRIZES)
        assert svc.prizes(ReferralCampaign(prize_text=" \n ")) == list(svc.DEFAULT_PRIZES)

    def test_mock_date_shows_until_its_day_ends_in_tashkent(self):
        campaign = ReferralCampaign(mock_date=date(2026, 10, 2))
        last_minute = datetime(2026, 10, 2, 18, 59, tzinfo=UTC)  # 23:59 in Tashkent
        assert svc.upcoming_mock_date(campaign, last_minute) == date(2026, 10, 2)
        assert svc.upcoming_mock_date(campaign, last_minute + timedelta(minutes=1)) is None
        assert svc.upcoming_mock_date(ReferralCampaign(), last_minute) is None


# ===== API =====


@pytest.fixture
def api_bot(monkeypatch, bot):
    monkeypatch.setattr(referral_endpoints, "get_bot", lambda: bot)
    return bot


class TestPublicLeaderboard:
    async def test_no_campaign(self, client: AsyncClient):
        r = await client.get("/api/v1/referrals/leaderboard")
        assert r.status_code == 200
        body = r.json()
        assert body["campaign"] is None and body["entries"] == []

    async def test_public_without_login_and_masked(
        self, client: AsyncClient, session, bot, campaign
    ):
        alice = await start(session, campaign, 1, first="Alice", last="Karimova")
        alice.username = "alice_secret"
        await invite(session, bot, campaign, alice, 10)
        await invite(session, bot, campaign, alice, 11)
        await start(session, campaign, 12, alice.ref_code)
        await session.commit()

        r = await client.get("/api/v1/referrals/leaderboard")
        assert r.status_code == 200
        body = r.json()
        assert body["campaign"]["is_accepting"] is True
        assert body["campaign"]["required_invites"] == 5
        assert body["entries"] == [{"rank": 1, "name": "Alice1 K.", "invites": 2}]
        assert body["total_participants"] == 4
        assert body["total_invites"] == 2
        assert "alice_secret" not in r.text and "tg_id" not in r.text

    async def test_shows_winner_after_finalize(self, client: AsyncClient, session, bot, campaign):
        alice = await start(session, campaign, 1, first="Alice")
        await invite(session, bot, campaign, alice, 10)
        campaign.is_active = False
        campaign.finalized_at = at(100)
        campaign.winner_tg_user_id = alice.id
        await session.commit()

        body = (await client.get("/api/v1/referrals/leaderboard")).json()
        assert body["campaign"]["is_accepting"] is False
        assert body["winner"] == {"rank": 1, "name": "Alice1", "invites": 1}

    async def test_shows_the_prizes_and_the_upcoming_mock_date(
        self, client: AsyncClient, session, campaign
    ):
        campaign.prize_text = None
        campaign.mock_date = (datetime.now(UTC) + timedelta(days=2)).date()
        await session.commit()

        body = (await client.get("/api/v1/referrals/leaderboard")).json()
        assert body["campaign"]["prizes"] == list(svc.DEFAULT_PRIZES)
        assert body["campaign"]["mock_date"] == campaign.mock_date.isoformat()
        assert body["winners"] == []

    async def test_hides_a_past_mock_date(self, client: AsyncClient, session, campaign):
        campaign.mock_date = date(2026, 1, 1)
        await session.commit()
        body = (await client.get("/api/v1/referrals/leaderboard")).json()
        assert body["campaign"]["mock_date"] is None

    async def test_shows_the_frozen_podium(self, client: AsyncClient, session, campaign):
        campaign.is_active = False
        campaign.finalized_at = at(100)
        campaign.podium = [
            {
                "place": 1,
                "prize": "Free SAT seat ($111)",
                "tg_user_id": 1,
                "tg_id": 555,
                "username": "alice_secret",
                "first_name": "Alice",
                "last_name": "Karimova",
                "invites": 9,
            },
            {
                "place": 2,
                "prize": "Telegram Premium",
                "tg_user_id": 2,
                "tg_id": 556,
                "username": None,
                "first_name": "Bob",
                "last_name": None,
                "invites": 4,
            },
        ]
        await session.commit()

        r = await client.get("/api/v1/referrals/leaderboard")
        assert r.json()["winners"] == [
            {"rank": 1, "name": "Alice K.", "invites": 9, "prize": "Free SAT seat ($111)"},
            {"rank": 2, "name": "Bob", "invites": 4, "prize": "Telegram Premium"},
        ]
        assert "alice_secret" not in r.text and "555" not in r.text


class TestAdminApi:
    async def test_student_forbidden(self, client: AsyncClient, user_token, campaign):
        for method, url in [
            ("get", "/api/v1/referrals/admin/campaigns"),
            ("get", f"/api/v1/referrals/admin/campaigns/{campaign.id}/participants"),
            ("get", f"/api/v1/referrals/admin/campaigns/{campaign.id}/export.csv"),
            ("post", f"/api/v1/referrals/admin/campaigns/{campaign.id}/recheck"),
        ]:
            r = await getattr(client, method)(url, headers=auth_headers(user_token))
            assert r.status_code == 403, url

    async def test_anonymous_unauthorized(self, client: AsyncClient):
        r = await client.get("/api/v1/referrals/admin/campaigns")
        assert r.status_code in (401, 403)

    async def test_campaign_crud_and_single_active(
        self, client: AsyncClient, marketing_token, campaign, api_bot
    ):
        h = auth_headers(marketing_token)
        r = await client.post(
            "/api/v1/referrals/admin/campaigns",
            json={"title": "Round 2", "required_invites": 3},
            headers=h,
        )
        assert r.status_code == 201
        new = r.json()
        assert new["is_active"] is False and new["channels"] == []

        r = await client.patch(
            f"/api/v1/referrals/admin/campaigns/{new['id']}",
            json={"prize_text": "Two free seats"},
            headers=h,
        )
        assert r.status_code == 200 and r.json()["prize_text"] == "Two free seats"

        r = await client.patch(
            f"/api/v1/referrals/admin/campaigns/{new['id']}",
            json={"mock_date": "2026-10-02"},
            headers=h,
        )
        assert r.status_code == 200 and r.json()["mock_date"] == "2026-10-02"

        r = await client.patch(
            f"/api/v1/referrals/admin/campaigns/{new['id']}",
            json={"starts_at": "2026-10-10T00:00:00Z", "ends_at": "2026-10-01T00:00:00Z"},
            headers=h,
        )
        assert r.status_code == 422

        activate = f"/api/v1/referrals/admin/campaigns/{new['id']}/activate"
        r = await client.post(activate, headers=h)
        assert r.status_code == 409  # no channel yet: every invite would count at once

        api_bot.chats["@mathtips"] = SimpleNamespace(
            id=-1003, type="channel", title="Math Tips", username="mathtips"
        )
        api_bot.set(-1003, BOT_ID, "administrator")
        r = await client.post(
            f"/api/v1/referrals/admin/campaigns/{new['id']}/channels",
            json={"chat": "@mathtips"},
            headers=h,
        )
        assert r.status_code == 201

        r = await client.post(activate, headers=h)
        assert r.status_code == 200 and r.json()["is_active"] is True

        campaigns = (await client.get("/api/v1/referrals/admin/campaigns", headers=h)).json()
        assert [c["id"] for c in campaigns if c["is_active"]] == [new["id"]]

    async def test_finalized_campaign_stays_active(
        self, client: AsyncClient, marketing_token, campaign, session
    ):
        campaign.finalized_at = at(100)
        await session.commit()
        r = await client.post(
            f"/api/v1/referrals/admin/campaigns/{campaign.id}/deactivate",
            headers=auth_headers(marketing_token),
        )
        assert r.status_code == 409

    async def test_running_campaign_keeps_its_last_channel(
        self, client: AsyncClient, marketing_token, campaign, session
    ):
        h = auth_headers(marketing_token)
        first, second = sorted(campaign.channels, key=lambda c: c.sort_order)
        second.is_active = False
        await session.commit()

        r = await client.delete(f"/api/v1/referrals/admin/channels/{first.id}", headers=h)
        assert r.status_code == 409
        r = await client.delete(f"/api/v1/referrals/admin/channels/{second.id}", headers=h)
        assert r.status_code == 204  # an inactive one can go

        campaign.is_active = False
        await session.commit()
        r = await client.delete(f"/api/v1/referrals/admin/channels/{first.id}", headers=h)
        assert r.status_code == 204

    async def test_removed_channel_comes_back_with_its_start_date(
        self, client: AsyncClient, marketing_token, campaign, session, api_bot
    ):
        # Removing and re-adding a channel (how one is edited) mustn't free the invites
        # that counted while it was required
        h = auth_headers(marketing_token)
        news = next(c for c in campaign.channels if c.chat_id == CH2)
        news_id, added = news.id, news.created_at

        r = await client.delete(f"/api/v1/referrals/admin/channels/{news_id}", headers=h)
        assert r.status_code == 204
        listed = (await client.get("/api/v1/referrals/admin/campaigns", headers=h)).json()
        assert [c["chat_id"] for c in listed[0]["channels"]] == [CH1]
        checked = await client.get(
            f"/api/v1/referrals/admin/campaigns/{campaign.id}/channels/check", headers=h
        )
        assert [c["chat_id"] for c in checked.json()] == [CH1, GROUP]

        api_bot.chats["@satnews"] = SimpleNamespace(
            id=CH2, type="channel", title="SAT News", username="satnews"
        )
        url = f"/api/v1/referrals/admin/campaigns/{campaign.id}/channels"
        r = await client.post(url, json={"chat": "@satnews", "title": "SAT News Daily"}, headers=h)
        assert r.status_code == 201
        assert (r.json()["id"], r.json()["title"]) == (news_id, "SAT News Daily")
        session.expire_all()
        back = await session.get(ReferralChannel, news_id)
        assert back.is_active and svc.same_time(back.created_at, added)

        r = await client.post(url, json={"chat": "@satnews"}, headers=h)
        assert r.status_code == 409

        # Back after a longer break, it's a new requirement: only what comes next needs it
        r = await client.delete(f"/api/v1/referrals/admin/channels/{news_id}", headers=h)
        assert r.status_code == 204
        back.updated_at = datetime.now(UTC) - timedelta(hours=1)
        await session.commit()
        r = await client.post(url, json={"chat": "@satnews"}, headers=h)
        assert r.status_code == 201 and r.json()["id"] == news_id
        session.expire_all()
        back = await session.get(ReferralChannel, news_id)
        assert back.is_active
        assert svc.as_utc(back.created_at) > datetime.now(UTC) - timedelta(minutes=5)

    async def test_basic_group_rejected(
        self, client: AsyncClient, marketing_token, campaign, api_bot
    ):
        # Its chat id changes when Telegram upgrades it, which would orphan the stored id
        api_bot.chats["@oldgroup"] = SimpleNamespace(
            id=-4001, type="group", title="Old group", username="oldgroup"
        )
        api_bot.set(-4001, BOT_ID, "administrator")
        h = auth_headers(marketing_token)
        for path in ("channels", "group"):
            r = await client.post(
                f"/api/v1/referrals/admin/campaigns/{campaign.id}/{path}",
                json={"chat": "@oldgroup"},
                headers=h,
            )
            assert r.status_code == 400 and "supergroup" in r.json()["detail"], path

    async def test_add_channel_requires_bot_admin(
        self, client: AsyncClient, marketing_token, campaign, api_bot
    ):
        chat = SimpleNamespace(id=-1003, type="channel", title="Math Tips", username="mathtips")
        api_bot.chats["@mathtips"] = chat
        url = f"/api/v1/referrals/admin/campaigns/{campaign.id}/channels"

        r = await client.post(
            url, json={"chat": "https://t.me/mathtips"}, headers=auth_headers(marketing_token)
        )
        assert r.status_code == 400
        assert "admin" in r.json()["detail"]

        api_bot.set(-1003, BOT_ID, "administrator")
        r = await client.post(
            url, json={"chat": "@mathtips"}, headers=auth_headers(marketing_token)
        )
        assert r.status_code == 201
        assert r.json()["join_url"] == "https://t.me/mathtips"
        assert r.json()["chat_id"] == -1003

        r = await client.post(url, json={"chat": "mathtips"}, headers=auth_headers(marketing_token))
        assert r.status_code == 409

    async def test_add_channel_rejects_private_invite_link(
        self, client: AsyncClient, marketing_token, campaign, api_bot
    ):
        r = await client.post(
            f"/api/v1/referrals/admin/campaigns/{campaign.id}/channels",
            json={"chat": "https://t.me/+AbCdEf123"},
            headers=auth_headers(marketing_token),
        )
        assert r.status_code == 400
        assert "/chatid" in r.json()["detail"]  # says how to get the id instead

    async def test_join_url_must_be_telegram(
        self, client: AsyncClient, marketing_token, campaign, api_bot
    ):
        api_bot.chats["@mathtips"] = SimpleNamespace(
            id=-1003, type="channel", title="Math Tips", username="mathtips"
        )
        api_bot.set(-1003, BOT_ID, "administrator")
        url = f"/api/v1/referrals/admin/campaigns/{campaign.id}/channels"
        h = auth_headers(marketing_token)

        r = await client.post(
            url, json={"chat": "@mathtips", "join_url": "https://evil.example/x"}, headers=h
        )
        assert r.status_code == 422
        assert "Telegram link" in r.text

        r = await client.post(
            url, json={"chat": "@mathtips", "join_url": "  https://t.me/+Invite123 "}, headers=h
        )
        assert r.status_code == 201
        assert r.json()["join_url"] == "https://t.me/+Invite123"

    async def test_bot_not_configured(
        self, client: AsyncClient, marketing_token, campaign, monkeypatch
    ):
        def _missing():
            raise TelegramNotConfiguredError("no token")

        monkeypatch.setattr(referral_endpoints, "get_bot", _missing)
        r = await client.post(
            f"/api/v1/referrals/admin/campaigns/{campaign.id}/channels",
            json={"chat": "@mathtips"},
            headers=auth_headers(marketing_token),
        )
        assert r.status_code == 503

    async def test_set_private_group(self, client: AsyncClient, marketing_token, campaign, api_bot):
        gid = -1001000000004
        api_bot.chats[str(gid)] = SimpleNamespace(
            id=gid, type="supergroup", title="Mock", username=None
        )
        url = f"/api/v1/referrals/admin/campaigns/{campaign.id}/group"
        h = auth_headers(marketing_token)

        r = await client.post(url, json={"chat": str(gid)}, headers=h)
        assert r.status_code == 400  # bot isn't an admin there yet

        api_bot.set(gid, BOT_ID, "administrator")
        r = await client.post(url, json={"chat": str(gid)}, headers=h)
        assert r.status_code == 200
        assert r.json()["private_group_chat_id"] == gid
        assert r.json()["private_group_invite_link"] == f"https://t.me/+fake{abs(gid)}"

        # A channel can't be the private group
        api_bot.chats["@satvalley"] = SimpleNamespace(
            id=CH1, type="channel", title="SAT VALLEY", username="satvalley"
        )
        r = await client.post(url, json={"chat": "@satvalley"}, headers=h)
        assert r.status_code == 400

    async def test_channel_check(self, client: AsyncClient, marketing_token, campaign, api_bot):
        api_bot.set(CH2, BOT_ID, "left")
        r = await client.get(
            f"/api/v1/referrals/admin/campaigns/{campaign.id}/channels/check",
            headers=auth_headers(marketing_token),
        )
        assert r.status_code == 200
        assert [(c["kind"], c["chat_id"], c["ok"]) for c in r.json()] == [
            ("channel", CH1, True),
            ("channel", CH2, False),
            ("group", GROUP, True),
        ]

        # The private group needs invite rights, not just admin
        api_bot.set(GROUP, BOT_ID, "member")
        r = await client.get(
            f"/api/v1/referrals/admin/campaigns/{campaign.id}/channels/check",
            headers=auth_headers(marketing_token),
        )
        group = next(c for c in r.json() if c["kind"] == "group")
        assert group["ok"] is False and group["channel_id"] is None

    async def test_campaign_shows_winner(
        self, client: AsyncClient, marketing_token, session, campaign
    ):
        alice = await start(session, campaign, 1, first="Alice", last="Karimova")
        alice.username = "alice_k"
        campaign.is_active = False
        campaign.finalized_at = at(100)
        campaign.winner_tg_user_id = alice.id
        await session.commit()
        # The API shares this session; drop the copy loaded before the winner was set
        session.expire_all()

        r = await client.get(
            "/api/v1/referrals/admin/campaigns", headers=auth_headers(marketing_token)
        )
        assert r.status_code == 200
        assert r.json()[0]["winner"] == {
            "id": alice.id,
            "tg_id": 1,
            "username": "alice_k",
            "full_name": "Alice1 Karimova",
        }

    async def test_no_jobs_after_finalize(
        self, client: AsyncClient, marketing_token, session, campaign, api_bot
    ):
        campaign.finalized_at = at(100)
        await session.commit()
        base = f"/api/v1/referrals/admin/campaigns/{campaign.id}"
        for kind in ("recheck", "finalize"):
            r = await client.post(f"{base}/{kind}", headers=auth_headers(marketing_token))
            assert r.status_code == 409, kind
        assert referral_jobs._tasks == set()

    async def test_participants_invitees_disqualify_export(
        self, client: AsyncClient, marketing_token, session, bot, campaign
    ):
        h = auth_headers(marketing_token)
        alice = await start(session, campaign, 1, first="=HYPERLINK(")
        await invite(session, bot, campaign, alice, 10)
        await start(session, campaign, 11, alice.ref_code)
        await session.commit()
        base = f"/api/v1/referrals/admin/campaigns/{campaign.id}"

        r = await client.get(f"{base}/participants", headers=h)
        assert r.status_code == 200
        body = r.json()
        assert body["total"] == 3
        top = body["items"][0]
        assert (top["id"], top["counted"], top["pending"]) == (alice.id, 1, 1)
        assert body["items"][1]["referred_by_name"] == "=HYPERLINK(1"

        r = await client.get(f"{base}/participants", params={"search": "hyperlink"}, headers=h)
        assert [i["id"] for i in r.json()["items"]] == [alice.id]

        r = await client.get(f"{base}/participants/{alice.id}/invitees", headers=h)
        assert sorted(i["tg_id"] for i in r.json()) == [10, 11]

        r = await client.get(f"{base}/export.csv", headers=h)
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/csv")
        rows = list(csv.reader(io.StringIO(r.text.lstrip("﻿"))))
        assert rows[0][:3] == ["rank", "telegram_id", "username"]
        assert rows[1][0] == "1" and rows[1][3] == "'=HYPERLINK(1"

        r = await client.post(
            f"/api/v1/referrals/admin/participants/{alice.id}/disqualify",
            json={"reason": "Fake accounts"},
            headers=h,
        )
        assert r.status_code == 204
        board = (await client.get("/api/v1/referrals/leaderboard")).json()
        assert board["entries"] == []

        r = await client.post(
            f"/api/v1/referrals/admin/participants/{alice.id}/requalify", headers=h
        )
        assert r.status_code == 204

        stats = (await client.get(f"{base}/stats", headers=h)).json()
        assert stats["participants"] == 3 and stats["counted"] == 1 and stats["pending"] == 1

    async def test_recheck_job_runs_in_background(
        self,
        client: AsyncClient,
        marketing_token,
        session,
        db_engine,
        bot,
        campaign,
        api_bot,
        monkeypatch,
    ):
        monkeypatch.setattr(
            referral_jobs,
            "async_session_maker",
            async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False),
        )
        alice = await start(session, campaign, 1)
        await invite(session, bot, campaign, alice, 10)
        await invite(session, bot, campaign, alice, 11)
        await session.commit()
        bot.set(CH1, 11, "left")
        h = auth_headers(marketing_token)
        base = f"/api/v1/referrals/admin/campaigns/{campaign.id}"

        r = await client.post(f"{base}/recheck", headers=h)
        assert r.status_code == 202
        assert r.json()["running"] is True

        await asyncio.gather(*list(referral_jobs._tasks))
        # The job saved through its own session; drop this session's cached copy
        session.expire_all()
        r = await client.get(f"{base}/job", headers=h)
        body = r.json()
        assert body["running"] is False and body["error"] is None
        assert body["last_recheck_stats"]["revoked"] == 1
        assert body["checked"] == 2

    async def test_one_job_at_a_time(
        self, client: AsyncClient, marketing_token, db_engine, campaign, api_bot, monkeypatch
    ):
        monkeypatch.setattr(
            referral_jobs,
            "async_session_maker",
            async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False),
        )
        release = asyncio.Event()

        async def slow_recheck(session, bot, campaign, progress=None, **kw):
            await release.wait()
            return {"aborted": False, "revoked": 0}

        monkeypatch.setattr(svc, "recheck_campaign", slow_recheck)
        h = auth_headers(marketing_token)
        base = f"/api/v1/referrals/admin/campaigns/{campaign.id}"

        assert (await client.post(f"{base}/recheck", headers=h)).status_code == 202
        assert (await client.post(f"{base}/finalize", headers=h)).status_code == 409
        assert (await client.get(f"{base}/job", headers=h)).json()["running"] is True

        release.set()
        await asyncio.gather(*list(referral_jobs._tasks))
        assert (await client.get(f"{base}/job", headers=h)).json()["running"] is False
        # The lock is released, so a new job can start
        assert (await client.post(f"{base}/recheck", headers=h)).status_code == 202
        await asyncio.gather(*list(referral_jobs._tasks))


# ===== Background jobs =====


class TestBotMiddleware:
    async def test_committed_notices_go_out_when_cancelled(self, db_engine, bot):
        from app.bot.middlewares import DbSessionMiddleware

        middleware = DbSessionMiddleware(
            async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
        )

        async def handler(event, data):
            data["outbox"].append(svc.Notice(5, "subscription_confirmed"))
            await data["session"].commit()
            data["outbox"].append(svc.Notice(6, "subscription_confirmed"))
            raise asyncio.CancelledError  # e.g. the bot shutting down

        with pytest.raises(asyncio.CancelledError):
            await middleware(handler, SimpleNamespace(), {"bot": bot})
        # Only the notice whose change was committed is sent
        assert [chat for chat, _ in bot.sent] == [5]


class TestBotProcess:
    def test_bot_process_loads_every_mapper(self):
        # The bot runs in its own process: a model only the web app imports (User.ocr_jobs
        # -> OCRJob) broke the first query there
        code = (
            "import app.bot.main\n"
            "from sqlalchemy.orm import configure_mappers\n"
            "configure_mappers()\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert result.returncode == 0, result.stderr[-2000:]

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("123456789  # me", [123456789]),
            ("111 222", [111, 222]),
            ("111; 222,", [111, 222]),
            ("111,abc", [111]),
            ("", []),
        ],
    )
    def test_admin_ids_never_raise(self, raw, expected):
        assert Settings(telegram_admin_ids=raw).telegram_admin_ids_list == expected

    async def test_failed_join_check_is_retried(
        self, db_engine, session, bot, campaign, monkeypatch
    ):
        from app.bot.handlers import membership

        monkeypatch.setattr(
            membership,
            "async_session_maker",
            async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False),
        )
        alice = await start(session, campaign, 1)
        bob, _ = await invite(session, bot, campaign, alice, 2)
        bot.set(CH1, 2, "left")
        await svc.handle_member_left(session, bot, campaign, 2, now=at(10))
        await session.commit()
        assert bob.referral_status == REFERRAL_REVOKED

        # Back in the channel, but the check on the join update failed
        bot.set(CH1, 2, "member")
        bot.sent.clear()
        await membership.retry_join(bot, 2, delay=0)

        await session.refresh(bob)
        assert bob.referral_status == REFERRAL_COUNTED
        assert [chat for chat, _ in bot.sent] == [alice.tg_id]

    async def test_stale_button_press_still_onboards(self, session, bot, campaign):
        from app.bot.handlers import start as start_handler

        campaign.ends_at = None
        alice = await start(session, campaign, 1)
        bob = await start(session, campaign, 2, alice.ref_code)
        await session.commit()
        bot.join_all(2)
        photos = []

        async def send_photo(chat_id, photo, caption=None, **kw):
            photos.append(chat_id)
            return SimpleNamespace(photo=[SimpleNamespace(file_id="photo-id")])

        async def too_old(*a, **kw):
            # The check took longer than Telegram allows for answering the press
            raise TelegramBadRequest(method=None, message="Bad Request: query is too old")

        async def noop(*a, **kw):
            return None

        bot.send_photo = send_photo
        message = SimpleNamespace(
            chat=SimpleNamespace(id=2), message_id=1, answer=noop, delete=noop
        )
        cb = SimpleNamespace(from_user=SimpleNamespace(id=2), message=message, answer=too_old)
        outbox: list[svc.Notice] = []

        await start_handler._check_subscription(cb, message, bot, session, outbox, "satvalley_bot")
        assert bob.referral_status == REFERRAL_COUNTED
        assert [n.tg_id for n in outbox] == [alice.tg_id]
        assert [chat for chat, _ in bot.sent] == [2, 2]  # the rules, the note under the card
        assert photos == [2]  # the referral card

    async def test_second_press_while_checking_is_ignored(self, monkeypatch):
        from aiogram.types import Chat, Message

        from app.bot.handlers import start as start_handler

        release = asyncio.Event()
        checks = []

        async def slow_check(cb, message, *a):
            checks.append(message.message_id)
            await release.wait()

        monkeypatch.setattr(start_handler, "_check_subscription", slow_check)
        pressed = []

        async def cb_answer(text=None, show_alert=False):
            pressed.append(text)

        message = Message.model_construct(
            message_id=3, chat=Chat.model_construct(id=5, type="private")
        )
        cb = SimpleNamespace(message=message, answer=cb_answer)
        first = asyncio.create_task(start_handler.on_check_subscription(cb, None, None, [], "b"))
        await asyncio.sleep(0)
        await start_handler.on_check_subscription(cb, None, None, [], "b")
        release.set()
        await first

        assert checks == [3]
        assert pressed == [None]  # the second press is only acknowledged
        assert not start_handler._checking


class TestInviteCard:
    """The post users forward to friends, and the note under it, within Telegram's limits."""

    LINK = "https://t.me/satvalley_bot?start=5pr396ad"
    MONTHS = [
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
    ]
    # The old "Who is SAT VALLEY?" part, taken out of every text
    FOUNDER_STORY = (
        "Humoyunbek",
        "Mirzayev",
        "founder",
        "in the photo",
        "Who is",
        "Carnegie",
        "Mellon",
        "Qatar",
        "scholarship",
        "courses",
        "offline",
        "670",
        "760",
        "780",
        "1400",
        "1540",
    )

    @staticmethod
    def html_ok(text: str) -> None:
        """Only tags Telegram's HTML mode knows, all closed, in order."""
        from html.parser import HTMLParser

        open_tags: list[str] = []

        class Check(HTMLParser):
            def handle_starttag(self, tag, attrs):
                assert tag in {"b", "i", "u", "a", "blockquote", "code"}, tag
                open_tags.append(tag)

            def handle_endtag(self, tag):
                assert open_tags and open_tags.pop() == tag, tag

        Check().feed(text)
        assert not open_tags

    async def test_the_post_fits_a_photo_caption(self, campaign):
        from app.bot import texts

        post = texts.card(campaign, self.LINK)
        self.html_ok(post)
        assert post.count(self.LINK) == 1
        assert texts.visible_length(post) <= texts.CAPTION_LIMIT

    async def test_the_note_shows_progress(self, campaign):
        from app.bot import texts

        note = texts.card_note(campaign, 2)
        self.html_ok(note)
        assert "2/5" in note
        past_the_goal = texts.card_note(campaign, 7)
        self.html_ok(past_the_goal)
        assert "5/5" in past_the_goal
        assert "7 ta taklif" in past_the_goal
        assert past_the_goal.endswith(
            "Davom eting: eng ko'p taklif qilgan ishtirokchi sovg'a yutadi."
        )

    async def test_profile_texts_fit(self):
        from app.bot import texts

        # Emoji take two UTF-16 units; hold both counts to the limit
        for text, limit in ((texts.BOT_DESCRIPTION, 512), (texts.BOT_SHORT_DESCRIPTION, 120)):
            assert len(text.encode("utf-16-le")) // 2 <= limit
            # Set once at startup, so nothing in them may go stale: no dates, no counts
            assert not any(re.search(rf"\b{month}\b", text) for month in self.MONTHS), text
            assert not re.search(r"\d+ ta (kanal|hamkasb|taklif)", text), text
        # No prizes: the reward is the private group's live lesson marathon
        assert "marafon" in texts.BOT_SHORT_DESCRIPTION
        assert "sovg'a" not in texts.BOT_DESCRIPTION + texts.BOT_SHORT_DESCRIPTION
        assert len(texts.BTN_JOIN) <= 28

    async def test_texts_list_every_prize_and_the_dates(self, campaign):
        from app.bot import texts

        campaign.prize_text = "Kitob\nFutbolka"
        mock = (datetime.now(UTC) + timedelta(days=2)).date()
        campaign.mock_date = mock
        day = texts._day(mock)
        post = texts.card(campaign, self.LINK)
        self.html_ok(post)
        assert texts.visible_length(post) <= texts.CAPTION_LIMIT
        assert f"Mock imtihon: <b>{day}</b>" in post and "(takliflar " in post
        rules = texts.rules(campaign)
        self.html_ok(rules)
        assert f"<b>{day}</b> kungi mock" in rules and "⏳ Takliflar " in rules
        top = texts.leaderboard(campaign, [(1, "Ali <b>", 3), (4, "Bek", 1)], (4, 1))
        self.html_ok(top)
        assert "Ali &lt;b&gt;" in top and "4. Bek" in top
        for text in (post, rules, top, texts.share_text(campaign)):
            for prize in ("Kitob", "Futbolka"):
                assert prize in text

        campaign.mock_date = date(2026, 1, 1)  # already held
        assert "Mock imtihon" not in texts.card(campaign, self.LINK)
        rules = texts.rules(campaign)
        assert "1-yanvar" not in rules and "mock" not in rules.lower()

    async def test_without_prizes_no_text_mentions_them(self, campaign):
        from app.bot import texts

        campaign.prize_text = None
        for text in (
            texts.welcome(campaign),
            texts.rules(campaign),
            texts.card(campaign, self.LINK),
            texts.card_note(campaign, 7),
            texts.share_text(campaign),
            texts.share_text_short(campaign),
            texts.progress(campaign, 5, 0, 1, 3, True),
            texts.leaderboard(campaign, [(1, "Ali", 3)], (1, 3)),
        ):
            assert "sovg'a" not in text and "🏆" not in text and "🥇 " not in text.split("\n")[-1]
            assert "marafon" in text or "Reyting" in text

    async def test_without_a_photo_the_post_is_text(
        self, session, bot, campaign, card_photo, monkeypatch
    ):
        from app.bot import flow, texts

        monkeypatch.setattr(flow, "PHOTO_PATH", card_photo.parent / "missing.jpg")
        user = await start(session, campaign, 1)
        await session.commit()
        photos = []

        async def send_photo(*a, **kw):
            photos.append(a)

        bot.send_photo = send_photo
        await flow.send_card(bot, 1, session, campaign, user, "satvalley_bot")

        assert photos == []
        post, note = [text for _, text in bot.sent]
        assert texts.invite_link("satvalley_bot", user.ref_code) in post
        assert "0/5" in note

    async def test_a_long_prize_sends_the_post_as_text(self, session, bot, campaign):
        from app.bot import flow, texts

        campaign.prize_text = "A" * 1100
        user = await start(session, campaign, 1)
        await session.commit()
        photos = []

        async def send_photo(*a, **kw):
            photos.append(a)

        bot.send_photo = send_photo
        await flow.send_card(bot, 1, session, campaign, user, "satvalley_bot")

        assert photos == []  # too long for a caption
        post, note = [text for _, text in bot.sent]
        assert texts.visible_length(post) > texts.CAPTION_LIMIT
        assert texts.invite_link("satvalley_bot", user.ref_code) in post
        assert "0/5" in note

    async def test_a_refused_share_text_falls_back_to_the_short_one(self, session, bot, campaign):
        from app.bot import flow, keyboards, texts

        user = await start(session, campaign, 1)
        await session.commit()
        link = texts.invite_link("satvalley_bot", user.ref_code)
        full, short = (
            keyboards.share(link, text).inline_keyboard[0][0].url
            for text in (texts.share_text(campaign), texts.share_text_short(campaign))
        )
        buttons = []

        async def send_photo(*a, **kw):
            return SimpleNamespace(photo=[SimpleNamespace(file_id="photo-id")])

        async def send_message(chat_id, text, reply_markup=None, **kw):
            url = reply_markup.inline_keyboard[0][0].url
            buttons.append(url)
            if url == full:
                raise TelegramBadRequest(method=None, message="Bad Request: BUTTON_URL_INVALID")

        bot.send_photo = send_photo
        bot.send_message = send_message
        await flow.send_card(bot, 1, session, campaign, user, "satvalley_bot")

        assert buttons == [full, short]  # the full share text, then the short one
        assert "SAT%20USTAMA" in short

    async def test_the_share_button_carries_the_link_and_text(self, campaign):
        from urllib.parse import parse_qs, urlparse

        from app.bot import keyboards, texts

        url = keyboards.share(self.LINK, texts.share_text(campaign)).inline_keyboard[0][0].url
        query = parse_qs(urlparse(url).query)
        assert query["url"] == [self.LINK]
        assert "SAT USTAMA" in query["text"][0]
        assert "<" not in query["text"][0]  # plain text, no HTML

    def test_no_founder_story_in_any_text(self, clock):
        from app.bot import texts

        clock.set(noon(texts.SAT_DAYS[0] - timedelta(days=3)))
        default = text_campaign(
            mock_date=texts.SAT_DAYS[0] - timedelta(days=1), ends_at=noon(texts.SAT_DAYS[0])
        )
        custom = text_campaign(channels=1, required_invites=2, prize_text="Books & notes\nA hoodie")
        for campaign in (default, custom):
            for text in (
                texts.welcome(campaign),
                texts.rules(campaign),
                texts.card(campaign, self.LINK),
                texts.card_note(campaign, 0),
                texts.card_note(campaign, campaign.required_invites + 2),
                texts.share_text(campaign),
                texts.share_text_short(campaign),
                texts.progress(campaign, 1, 1, 3, 10, False),
                texts.leaderboard(campaign, [(1, "Ali", 3)], (1, 3)),
                texts.BOT_DESCRIPTION,
                texts.BOT_SHORT_DESCRIPTION,
            ):
                for words in self.FOUNDER_STORY:
                    assert words.lower() not in text.lower(), (words, text)

    def test_next_sat_is_the_first_sat_after_the_day(self):
        from app.bot import texts

        days = texts.SAT_DAYS
        assert list(days) == sorted(set(days))
        assert all(day.weekday() == 5 for day in days)  # SATs are on Saturdays
        for day, following in pairwise(days):
            assert texts.next_sat(day - timedelta(days=1)) == day
            assert texts.next_sat(day) == following  # on an SAT day: the next one
        assert texts.next_sat(days[-1] - timedelta(days=1)) == days[-1]
        assert texts.next_sat(days[-1]) is None  # past the last day we know
        assert texts.next_sat(days[-1] + timedelta(days=100)) is None

    def test_a_mock_the_day_before_an_sat_names_that_sat(self, clock):
        from app.bot import texts

        for sat in texts.SAT_DAYS:
            mock = sat - timedelta(days=1)
            clock.set(noon(mock - timedelta(days=2)))
            campaign = text_campaign(mock_date=mock)
            day = texts._day(mock)
            month = texts.MONTHS[sat.month - 1]
            headline = f"{month.capitalize()} SAT'ida Math 750+ oling — maoshga 50% ustama"
            post = texts.card(campaign, self.LINK)
            self.html_ok(post)
            assert post.startswith(
                f"<b>{headline} 🎯</b>\n📅 Mock imtihon: <b>{day}</b>, haqiqiy SAT'dan bir kun "
                "oldin\n"
            )
            assert (
                f"<b>{day}</b> kuni to'liq SAT Math mock imtihoni — {month} SAT'idan bir kun "
                "oldin.\n" in texts.welcome(campaign)
            )
            assert texts.share_text(campaign).startswith(
                f"👆 {headline}.\n📅 Mock imtihon: {day}, haqiqiy SAT'dan bir kun oldin\n"
            )
            assert texts.share_text_short(campaign) == (
                f"👆 {headline}. Azizbek SAT USTAMA — Yopiq guruhda: jonli darslar marafoni."
            )

    def test_the_sat_is_named_only_when_it_is_close(self, clock):
        from app.bot import texts

        def texts_for(mock):
            clock.set(noon(mock))  # the mock day itself: still to come
            campaign = text_campaign(mock_date=mock)
            post, welcome = texts.card(campaign, self.LINK), texts.welcome(campaign)
            return post, welcome, texts.share_text_short(campaign)

        def month(day):
            return texts.MONTHS[day.month - 1]

        sat = texts.SAT_DAYS[-1]
        post, welcome, _ = texts_for(sat - timedelta(days=18))
        assert f"{month(sat).capitalize()} SAT'ida Math 750+" in post
        assert "</b>, haqiqiy SAT'dan 18 kun oldin\n" in post
        assert f"{month(sat)} SAT'idan 18 kun oldin.\n" in welcome

        # A mock on an SAT day gets people ready for the next SAT
        on_sat, following = next(
            (a, b) for a, b in pairwise(texts.SAT_DAYS) if (b - a).days <= texts.MAX_HOOK_GAP
        )
        _, welcome, short = texts_for(on_sat)
        assert f"{month(following).capitalize()} SAT'ida Math 750+" in short
        assert f"{month(following)} SAT'idan {(following - on_sat).days} kun oldin." in welcome

        # The SAT is named up to MAX_HOOK_GAP days ahead, and no further
        sat = next(b for a, b in pairwise(texts.SAT_DAYS) if (b - a).days > texts.MAX_HOOK_GAP + 1)
        _, welcome, _ = texts_for(sat - timedelta(days=texts.MAX_HOOK_GAP))
        assert f"{month(sat)} SAT'idan {texts.MAX_HOOK_GAP} kun oldin." in welcome
        far = sat - timedelta(days=texts.MAX_HOOK_GAP + 1)
        for mock in (far, texts.SAT_DAYS[-1] + timedelta(days=5)):
            post, welcome, short = texts_for(mock)
            for text in (post, short):
                assert "SAT Math 750+ — maoshingizga 50% ustama" in text
            assert f"📅 Mock imtihon: <b>{texts._day(mock)}</b>\n" in post  # the day alone
            assert f"<b>{texts._day(mock)}</b> kuni to'liq SAT Math mock imtihoni.\n" in welcome
            for text in (post, welcome, short):
                assert "SAT'ida" not in text and "SAT'idan" not in text, text

    def test_without_an_upcoming_mock_no_day_is_named(self, clock):
        from app.bot import texts

        held = texts.SAT_DAYS[0] - timedelta(days=1)
        clock.set(noon(held + timedelta(days=1)))  # the mock was yesterday
        for campaign in (text_campaign(), text_campaign(mock_date=held)):
            welcome, rules = texts.welcome(campaign), texts.rules(campaign)
            post, note = texts.card(campaign, self.LINK), texts.card_note(campaign, 0)
            share, short = texts.share_text(campaign), texts.share_text_short(campaign)
            for text in (welcome, rules, post, note, share, short):
                # No end date either, so no month at all
                assert not any(re.search(rf"\b{month}\b", text) for month in self.MONTHS), text
                assert "📅" not in text
            for text in (welcome, rules, post, note):
                self.html_ok(text)
            assert texts.visible_length(post) <= texts.CAPTION_LIMIT
            assert "\n🎥 Yopiq guruhda: jonli darslar marafoni.\n" in welcome
            assert "jonli darslar marafoni bo'lib o'tadi." in rules
            assert "⏳" not in rules
            for text in (post, share, short):
                assert "SAT Math 750+ — maoshingizga 50% ustama" in text
            assert short.endswith("Azizbek SAT USTAMA — Yopiq guruhda: jonli darslar marafoni.")
            assert note.endswith("\n\n📈 Natija: <b>0/5</b>")

    def test_one_prize_one_channel_one_invite(self):
        from app.bot import texts

        campaign = text_campaign(
            channels=1, required_invites=1, prize_text="A free SAT seat ($111)"
        )
        welcome = texts.welcome(campaign)
        self.html_ok(welcome)
        assert (
            "\n🔓 Yopiq guruhga kirish uchun kanalimizga obuna bo'ling va 1 ta hamkasbingizni "
            "taklif qiling.\n" in welcome
        )
        assert (
            "\n🎥 Yopiq guruhda: jonli darslar marafoni. Eng faol ishtirokchi yutug'i: "
            "A free SAT seat ($111).\n" in welcome
        )
        rules = texts.rules(campaign)
        assert "kanalimizga obuna bo'lsa, taklif hisoblanadi.\n3. <b>1 ta taklif</b>ga" in rules
        assert (
            "\n🏆 <b>Eng ko'p taklif qilgan ishtirokchi yutadi</b>\n🥇 A free SAT seat ($111)\n\n"
            in rules
        )
        post = texts.card(campaign, self.LINK)
        assert (
            "\n🏆 <b>Eng ko'p taklif qilgan ishtirokchi yutadi</b>:\n🥇 A free SAT seat ($111)\n\n"
            in post
        )
        assert "kanalimizga obuna bo'ling va 1 ta hamkasbingizni taklif qiling.\n" in post
        assert texts.share_text_short(campaign).endswith(
            " Eng faol ishtirokchi yutug'i: A free SAT seat ($111)."
        )
        assert texts.card_note(campaign, 0).endswith("\n\n📈 Natija: <b>0/1</b>")
        assert texts.card_note(campaign, 1).endswith(
            "\n\n📈 Natija: <b>1/1</b>\n🏆 Davom eting: eng ko'p taklif qilgan ishtirokchi "
            "sovg'a yutadi."
        )

        campaign.prize_text = "Books & notes"  # escaped for HTML only
        assert "Eng faol ishtirokchi yutug'i: Books &amp; notes." in texts.welcome(campaign)
        assert texts.share_text_short(campaign).endswith(
            "Eng faol ishtirokchi yutug'i: Books & notes."
        )
        assert "\n🥇 Books & notes\n" in texts.share_text(campaign)

        campaign.prize_text = "A" * (texts.FIRST_PRIZE_MAX + 1)  # too long for one line
        assert " Eng faol ishtirokchi sovg'a yutadi.\n" in texts.welcome(campaign)
        assert texts.share_text_short(campaign).endswith(" Eng faol ishtirokchi sovg'a yutadi.")
        campaign.prize_text += "\nA book"
        assert " Eng faol 2 kishi sovg'a yutadi.\n" in texts.welcome(campaign)


class TestSetup:
    """The bot tells the admins a chat's id, since private invite links can't be looked up."""

    @pytest.fixture
    def admins(self, monkeypatch):
        from app.core.config import settings

        monkeypatch.setattr(settings, "telegram_admin_ids", "111 222")

    @pytest.fixture
    def setup_bot(self):
        bot = FakeBot()

        async def send_message(chat_id, text, **kw):
            if chat_id == 222:  # never started the bot
                raise TelegramForbiddenError(
                    method=None, message="Forbidden: bot can't initiate conversation with a user"
                )
            bot.sent.append((chat_id, text))

        bot.send_message = send_message
        return bot

    @staticmethod
    def member_update(kind: str, old: str, new: str, can_invite: bool = True):
        return SimpleNamespace(
            chat=SimpleNamespace(id=-1001234567890, type=kind, title="Mock <exam>"),
            old_chat_member=SimpleNamespace(status=old),
            new_chat_member=SimpleNamespace(status=new, can_invite_users=can_invite),
        )

    @pytest.mark.parametrize(
        ("kind", "status", "can_invite", "says"),
        [
            ("supergroup", "administrator", True, "chat ID ni saytdagi"),
            ("supergroup", "administrator", False, "havola orqali taklif qilish"),
            ("supergroup", "member", False, "hali admin emasman"),
            ("group", "administrator", True, "oddiy guruh"),
            ("channel", "administrator", True, "@username"),
        ],
    )
    async def test_added_to_chat_messages_admins_its_id(
        self, admins, setup_bot, kind, status, can_invite, says
    ):
        from app.bot.handlers import setup

        event = self.member_update(kind, "left", status, can_invite)
        await setup.on_bot_membership(event, setup_bot)

        # 222 never started the bot: skipped without failing the others
        assert [chat for chat, _ in setup_bot.sent] == [111]
        text = setup_bot.sent[0][1]
        assert "<code>-1001234567890</code>" in text
        assert "Mock &lt;exam&gt;" in text
        assert says in text

    @pytest.mark.parametrize(("old", "sent"), [("administrator", 1), ("left", 0)])
    async def test_removed_from_chat(self, admins, setup_bot, old, sent):
        from app.bot.handlers import setup

        await setup.on_bot_membership(self.member_update("channel", old, "kicked"), setup_bot)
        assert len(setup_bot.sent) == sent

    async def test_upgrade_to_supergroup_reports_new_id(self, admins, setup_bot):
        from app.bot.handlers import setup

        message = SimpleNamespace(
            chat=SimpleNamespace(id=-1009999, title="Mock"), migrate_from_chat_id=-4444
        )
        await setup.on_upgraded(message, setup_bot)
        assert "<code>-1009999</code>" in setup_bot.sent[0][1]

    @pytest.mark.parametrize(("sender", "replies"), [(111, 1), (333, 0)])
    async def test_chatid_answers_admins_only(self, admins, sender, replies):
        from app.bot.handlers import setup

        replied = []

        async def reply(text, **kw):
            replied.append(text)

        message = SimpleNamespace(
            from_user=SimpleNamespace(id=sender), chat=SimpleNamespace(id=-100555), reply=reply
        )
        await setup.chat_id(message)
        assert len(replied) == replies
        if replies:
            assert "<code>-100555</code>" in replied[0]

    def test_setup_router_runs_before_the_catch_all(self):
        from app.bot.handlers import build_router

        names = [r.name for r in build_router().sub_routers]
        assert names.index("setup") < names.index("menu")


class FakeRedis:
    def __init__(self):
        self.data: dict[str, str] = {}

    async def get(self, key):
        return self.data.get(key)

    async def exists(self, key):
        return int(key in self.data)


class TestJobs:
    async def test_state_left_by_a_dead_process_reads_interrupted(self):
        referral_jobs._local_state[7] = {"running": True, "kind": "recheck", "checked": 3}
        state = await referral_jobs.get_state(7)
        assert state["running"] is False and state["error"] == referral_jobs.INTERRUPTED
        assert state["checked"] == 3

        referral_jobs._running.add(7)  # still running in this process
        assert (await referral_jobs.get_state(7))["running"] is True

    async def test_redis_state_without_lock_reads_interrupted(self, monkeypatch):
        redis = FakeRedis()
        monkeypatch.setattr(referral_jobs, "get_redis", lambda: redis)
        redis.data["referral:job:7:state"] = '{"running": true, "kind": "finalize"}'

        state = await referral_jobs.get_state(7)
        assert state["running"] is False and state["error"] == referral_jobs.INTERRUPTED

        redis.data["referral:job:7:lock"] = "token"
        assert (await referral_jobs.get_state(7))["running"] is True

    async def test_local_lock_job_still_running_after_redis_recovers(self, monkeypatch):
        # Started while Redis was down (no Redis lock), then its progress reached Redis
        redis = FakeRedis()
        monkeypatch.setattr(referral_jobs, "get_redis", lambda: redis)
        redis.data["referral:job:7:state"] = '{"running": true, "kind": "recheck"}'
        referral_jobs._running.add(7)
        assert (await referral_jobs.get_state(7))["running"] is True

    async def test_heartbeat_extends_the_lock(self, db_engine, campaign, bot, monkeypatch):
        monkeypatch.setattr(
            referral_jobs,
            "async_session_maker",
            async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False),
        )
        monkeypatch.setattr(referral_jobs, "HEARTBEAT", 0.01)
        extended = asyncio.Event()

        async def extend(campaign_id, token):
            extended.set()

        async def slow(session, bot, campaign, progress=None, **kw):
            # e.g. stuck in flood waits: no progress callbacks for a long time
            await asyncio.wait_for(extended.wait(), 5)
            return {"aborted": False}

        monkeypatch.setattr(referral_jobs, "_extend", extend)
        monkeypatch.setattr(svc, "recheck_campaign", slow)
        assert await referral_jobs.start_job(campaign.id, "recheck", bot)
        await asyncio.gather(*list(referral_jobs._tasks))

        state = await referral_jobs.get_state(campaign.id)
        assert extended.is_set()
        assert state["running"] is False and state["error"] is None

    async def test_cancelled_job_records_interruption(self, db_engine, campaign, bot, monkeypatch):
        monkeypatch.setattr(
            referral_jobs,
            "async_session_maker",
            async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False),
        )
        started = asyncio.Event()

        async def hang(session, bot, campaign, progress=None, **kw):
            started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(svc, "recheck_campaign", hang)
        assert await referral_jobs.start_job(campaign.id, "recheck", bot)
        await started.wait()

        for task in list(referral_jobs._tasks):
            task.cancel()
        await asyncio.gather(*list(referral_jobs._tasks), return_exceptions=True)

        state = await referral_jobs.get_state(campaign.id)
        assert state["running"] is False and state["error"] == referral_jobs.INTERRUPTED
        # The lock was released with it
        monkeypatch.setattr(svc, "recheck_campaign", lambda *a, **kw: asyncio.sleep(0, {}))
        assert await referral_jobs.start_job(campaign.id, "recheck", bot)
        await asyncio.gather(*list(referral_jobs._tasks))
