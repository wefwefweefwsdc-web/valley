"""
Phase 1 of the mock brief: the mock lifecycle (open, close, release), one code
namespace for mocks and polls, and the new sitting tables.
"""

from datetime import UTC, datetime

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.codes import SAFE_ALPHABET, normalise_code
from app.models import MockEntry, MockEntryStatus, Poll, Test, TestAttempt, User
from app.models.enums import AttemptStatus, TestType
from app.services import codes as codes_service
from app.services.codes import CodeSpaceExhaustedError, new_access_code, new_display_id
from app.services.mock_queue import CLOSED_FOR_GOOD
from tests.conftest import auth_headers
from tests.test_mock_gate import get_attempt, hand_in_paper, sit_whole_test, start

LEGACY_CODE = "ABCD2345"


@pytest_asyncio.fixture
async def mock(db_session: AsyncSession) -> Test:
    """An open mock with no questions: enough for everything that doesn't sit it."""
    test = Test(
        title="Mock 1",
        test_type=TestType.FULL_TEST,
        time_limit_minutes=134,
        is_published=True,
        is_mock=True,
        mock_code=LEGACY_CODE,
        mock_status="active",
    )
    db_session.add(test)
    await db_session.commit()
    return test


@pytest_asyncio.fixture
async def mock_sat(db_session: AsyncSession, test_full_sat: Test) -> Test:
    test_full_sat.is_mock = True
    test_full_sat.mock_code = LEGACY_CODE
    test_full_sat.mock_status = "active"
    await db_session.commit()
    return test_full_sat


async def set_status(client: AsyncClient, token: str, test_id: int, new_status: str):
    return await client.patch(
        f"/api/v1/tests/{test_id}/mock-status",
        headers=auth_headers(token),
        json={"status": new_status},
    )


async def release(client: AsyncClient, token: str, test_id: int):
    return await client.post(
        f"/api/v1/tests/{test_id}/release-review", headers=auth_headers(token)
    )


async def resolve(client: AsyncClient, token: str, code: str):
    return await client.post(
        "/api/v1/codes/resolve", headers=auth_headers(token), json={"code": code}
    )


# ===== Closing and releasing =====


class TestReleaseReview:
    async def test_the_mock_must_be_closed_first(
        self, client: AsyncClient, test_admin, admin_token, mock
    ):
        response = await release(client, admin_token, mock.id)

        assert response.status_code == 409
        assert response.json()["detail"] == "Close the mock before releasing its review."

    async def test_only_a_mock_holds_its_review(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token, mock
    ):
        mock.is_mock = False
        await db_session.commit()

        assert (await release(client, admin_token, mock.id)).status_code == 400

    async def test_unknown_test(self, client: AsyncClient, test_admin, admin_token):
        assert (await release(client, admin_token, 999_999)).status_code == 404

    async def test_students_cannot_release(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token, mock
    ):
        mock.mock_status = "expired"
        await db_session.commit()

        assert (await release(client, user_token, mock.id)).status_code == 403
        await db_session.refresh(mock)
        assert mock.review_released is False

    async def test_waits_for_everyone_still_sitting(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_user: User,
        test_admin,
        admin_token,
        mock,
    ):
        db_session.add(
            TestAttempt(
                user_id=test_user.id,
                test_id=mock.id,
                status=AttemptStatus.IN_PROGRESS,
                started_at=datetime.now(UTC),
                domain_breakdown={
                    "_config": {"mock": True, "scope": "full", "time_multiplier": 1.0}
                },
            )
        )
        # Closed behind the close's back: the close itself would have handed it in
        mock.mock_status = "expired"
        await db_session.commit()

        response = await release(client, admin_token, mock.id)

        assert response.status_code == 409
        assert response.json()["detail"].startswith("1 student is still sitting")

    async def test_release_is_idempotent(
        self, client: AsyncClient, test_admin, admin_token, mock
    ):
        await set_status(client, admin_token, mock.id, "expired")

        first = await release(client, admin_token, mock.id)
        second = await release(client, admin_token, mock.id)

        assert first.status_code == 200, first.text
        assert first.json()["review_released"] is True
        assert second.status_code == 200
        assert second.json()["review_released"] is True

    async def test_released_review_opens_for_the_student(
        self, client: AsyncClient, test_user, user_token, test_admin, admin_token, mock_sat
    ):
        attempt_id = await sit_whole_test(client, user_token, mock_sat.id)
        await set_status(client, admin_token, mock_sat.id, "expired")
        assert (await get_attempt(client, user_token, attempt_id))["review_available"] is False

        assert (await release(client, admin_token, mock_sat.id)).status_code == 200

        assert (await get_attempt(client, user_token, attempt_id))["review_available"] is True
        review = await client.get(
            f"/api/v1/attempts/{attempt_id}/review", headers=auth_headers(user_token)
        )
        assert review.status_code == 200


class TestReleasedStaysClosed:
    @pytest_asyncio.fixture(autouse=True)
    async def _released(self, client: AsyncClient, test_admin, admin_token, mock):
        await set_status(client, admin_token, mock.id, "expired")
        assert (await release(client, admin_token, mock.id)).status_code == 200

    @pytest.mark.parametrize("new_status", ["active", "draft"])
    async def test_mock_status_refuses(
        self, client: AsyncClient, admin_token, mock, new_status
    ):
        response = await set_status(client, admin_token, mock.id, new_status)

        assert response.status_code == 409
        assert response.json()["detail"] == CLOSED_FOR_GOOD

    async def test_patch_refuses_and_changes_nothing(
        self, client: AsyncClient, db_session: AsyncSession, admin_token, mock
    ):
        response = await client.patch(
            f"/api/v1/tests/{mock.id}",
            headers=auth_headers(admin_token),
            json={"title": "Renamed", "mock_status": "active"},
        )

        assert response.status_code == 409
        await db_session.refresh(mock)
        assert mock.title == "Mock 1"
        assert mock.mock_status == "expired"

    async def test_generate_code_refuses(
        self, client: AsyncClient, db_session: AsyncSession, admin_token, mock
    ):
        response = await client.post(
            f"/api/v1/tests/{mock.id}/generate-code", headers=auth_headers(admin_token)
        )

        assert response.status_code == 409
        await db_session.refresh(mock)
        assert mock.mock_code == LEGACY_CODE

    async def test_closing_again_is_a_no_op(self, client: AsyncClient, admin_token, mock):
        assert (await set_status(client, admin_token, mock.id, "expired")).status_code == 200


class TestLifecycleTimes:
    async def test_launch_close_and_no_reopen(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_full_sat: Test,
    ):
        test = test_full_sat
        test.is_mock = True
        test.mock_status = "draft"
        await db_session.commit()

        # A code alone launches nothing
        coded = await client.post(
            f"/api/v1/tests/{test.id}/generate-code", headers=auth_headers(admin_token)
        )
        assert coded.status_code == 200, coded.text
        assert coded.json()["mock_status"] == "draft"
        assert coded.json()["launched_at"] is None

        opened = await set_status(client, admin_token, test.id, "active")
        assert opened.status_code == 200, opened.text
        detail = await client.get(f"/api/v1/tests/{test.id}", headers=auth_headers(admin_token))
        assert detail.json()["launched_at"] is not None
        assert detail.json()["closed_at"] is None
        launched_at = detail.json()["launched_at"]

        assert (await set_status(client, admin_token, test.id, "expired")).status_code == 200
        await db_session.refresh(test)
        assert test.closed_at is not None

        # A closed mock stays closed: another sitting is another paper
        reopened = await set_status(client, admin_token, test.id, "active")
        assert reopened.status_code == 409
        assert reopened.json()["detail"] == CLOSED_FOR_GOOD
        detail = await client.get(f"/api/v1/tests/{test.id}", headers=auth_headers(admin_token))
        assert detail.json()["mock_status"] == "expired"
        assert detail.json()["closed_at"] is not None
        assert detail.json()["launched_at"] == launched_at

    async def test_bad_status(self, client: AsyncClient, test_admin, admin_token, mock):
        assert (await set_status(client, admin_token, mock.id, "paused")).status_code == 400


# ===== Codes =====


class TestCodes:
    def test_normalise_code(self):
        assert normalise_code("  abc-d23 ") == "ABCD23"
        assert normalise_code("ab cd-23-45") == "ABCD2345"

    async def test_generated_mock_code_is_six_safe_characters(
        self, client: AsyncClient, test_admin, admin_token, mock
    ):
        response = await client.post(
            f"/api/v1/tests/{mock.id}/generate-code", headers=auth_headers(admin_token)
        )

        code = response.json()["mock_code"]
        assert len(code) == 6
        assert set(code) <= set(SAFE_ALPHABET)

    async def test_poll_codes_skip_codes_a_mock_uses(
        self, client: AsyncClient, monkeypatch, test_admin, admin_token, mock
    ):
        draws = iter([LEGACY_CODE, "PQRS23"])
        monkeypatch.setattr(codes_service, "random_code", lambda: next(draws))

        response = await client.post(
            "/api/v1/polls", headers=auth_headers(admin_token), json={"title": "Quiz"}
        )

        assert response.status_code == 201, response.text
        assert response.json()["access_code"] == "PQRS23"

    async def test_mock_codes_skip_codes_a_poll_uses(
        self, db_session: AsyncSession, monkeypatch, test_admin: User
    ):
        db_session.add(Poll(title="Quiz", access_code="PQRS23", created_by_id=test_admin.id))
        await db_session.commit()
        draws = iter(["PQRS23", "WXYZ89"])
        monkeypatch.setattr(codes_service, "random_code", lambda: next(draws))

        assert await new_access_code(db_session) == "WXYZ89"

    async def test_gives_up_after_eight_collisions(
        self, db_session: AsyncSession, monkeypatch, mock
    ):
        calls = []

        def always_taken() -> str:
            calls.append(1)
            return LEGACY_CODE

        monkeypatch.setattr(codes_service, "random_code", always_taken)

        with pytest.raises(CodeSpaceExhaustedError):
            await new_access_code(db_session)
        assert len(calls) == codes_service.MAX_TRIES

    async def test_join_and_start_accept_the_code_as_typed(
        self, client: AsyncClient, test_user, user_token, mock_sat
    ):
        joined = await client.post(
            "/api/v1/mock/join", headers=auth_headers(user_token), json={"code": " abcd-2345 "}
        )
        assert joined.status_code == 200, joined.text

        response = await client.post(
            "/api/v1/attempts",
            headers=auth_headers(user_token),
            json={"test_id": mock_sat.id, "access_code": " abcd-2345 "},
        )

        assert response.status_code == 201, response.text


class TestResolveCode:
    async def test_a_legacy_mock_code(self, client: AsyncClient, test_user, user_token, mock):
        response = await resolve(client, user_token, "abcd-2345")

        assert response.status_code == 200
        assert response.json() == {"kind": "mock", "id": mock.id}

    async def test_a_new_mock_code(
        self, client: AsyncClient, test_user, user_token, test_admin, admin_token, mock
    ):
        code = (
            await client.post(
                f"/api/v1/tests/{mock.id}/generate-code", headers=auth_headers(admin_token)
            )
        ).json()["mock_code"]

        response = await resolve(client, user_token, code.lower())

        assert response.json() == {"kind": "mock", "id": mock.id}

    async def test_a_poll_code(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token, test_admin
    ):
        poll = Poll(title="Quiz", access_code="PQRS23", created_by_id=test_admin.id)
        db_session.add(poll)
        await db_session.commit()

        response = await resolve(client, user_token, "pqrs23")

        assert response.json() == {"kind": "poll", "id": poll.id}

    @pytest.mark.parametrize("change", ["draft", "expired", "unpublished", "unknown"])
    async def test_every_miss_looks_the_same(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token, mock,
        change,
    ):
        code = LEGACY_CODE
        if change in ("draft", "expired"):
            mock.mock_status = change
        elif change == "unpublished":
            mock.is_published = False
        else:
            code = "ZZZZ99"
        await db_session.commit()

        response = await resolve(client, user_token, code)

        assert response.status_code == 404
        assert response.json()["detail"] == "No open mock test or poll uses this code."

    async def test_an_inactive_poll_is_a_miss(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token, test_admin
    ):
        db_session.add(
            Poll(title="Quiz", access_code="PQRS23", is_active=False, created_by_id=test_admin.id)
        )
        await db_session.commit()

        assert (await resolve(client, user_token, "PQRS23")).status_code == 404

    async def test_needs_a_login(self, client: AsyncClient, mock):
        response = await client.post("/api/v1/codes/resolve", json={"code": LEGACY_CODE})

        assert response.status_code in (401, 403)


# ===== Review on hand-in =====


class TestReviewOnSubmit:
    async def test_a_mock_can_open_its_review_on_hand_in(
        self,
        client: AsyncClient,
        test_user,
        user_token,
        test_admin,
        admin_token,
        mock_sat,
    ):
        patched = await client.patch(
            f"/api/v1/tests/{mock_sat.id}",
            headers=auth_headers(admin_token),
            json={"review_on_submit": True},
        )
        assert patched.status_code == 200, patched.text

        attempt_id = (await start(client, user_token, mock_sat.id))["id"]
        # Mid-sitting nothing opens
        assert (await get_attempt(client, user_token, attempt_id))["review_available"] is False

        for _ in range(4):
            if (await hand_in_paper(client, user_token, mock_sat.id))["phase"] == "finished":
                break

        attempt = await get_attempt(client, user_token, attempt_id)
        assert attempt["review_available"] is True
        review = await client.get(
            f"/api/v1/attempts/{attempt_id}/review", headers=auth_headers(user_token)
        )
        assert review.status_code == 200


# ===== Sitting tables =====


class TestMockEntries:
    async def test_one_entry_per_student_per_mock(
        self, db_session: AsyncSession, test_user: User, mock
    ):
        db_session.add(
            MockEntry(
                test_id=mock.id, user_id=test_user.id, display_id=await new_display_id(db_session)
            )
        )
        await db_session.commit()

        db_session.add(
            MockEntry(
                test_id=mock.id, user_id=test_user.id, display_id=await new_display_id(db_session)
            )
        )
        with pytest.raises(IntegrityError):
            await db_session.commit()
        await db_session.rollback()

    async def test_new_entries_wait(self, db_session: AsyncSession, test_user: User, mock):
        entry = MockEntry(
            test_id=mock.id, user_id=test_user.id, display_id=await new_display_id(db_session)
        )
        db_session.add(entry)
        await db_session.commit()
        await db_session.refresh(entry)

        assert entry.status == MockEntryStatus.WAITING
        assert entry.extension_minutes == 0
        assert entry.fullscreen_exits == 0

    async def test_display_ids_skip_taken_ones(
        self, db_session: AsyncSession, monkeypatch, test_user: User, mock
    ):
        db_session.add(MockEntry(test_id=mock.id, user_id=test_user.id, display_id="HJKL23"))
        await db_session.commit()
        draws = iter(["HJKL23", "MNPQ45"])
        monkeypatch.setattr(codes_service, "random_code", lambda: next(draws))

        assert await new_display_id(db_session) == "MNPQ45"


# ===== Fixes from the Phase 0 review =====


def mock_config(**overrides) -> dict:
    config = {"time_multiplier": 1.0, "scope": "full", "mock": True, **overrides}
    return {"_config": config}


async def add_attempt(
    db_session: AsyncSession, user: User, test: Test, status: AttemptStatus, **config
) -> TestAttempt:
    attempt = TestAttempt(
        user_id=user.id,
        test_id=test.id,
        status=status,
        started_at=datetime.now(UTC),
        domain_breakdown=mock_config(**config),
    )
    db_session.add(attempt)
    await db_session.commit()
    return attempt


class TestOneSitting:
    async def test_a_leftover_sitting_is_not_resumed_after_hand_in(
        self, client: AsyncClient, db_session: AsyncSession, test_user: User, user_token, mock
    ):
        # Two racing starts left a second sitting in progress next to the finished one
        await add_attempt(db_session, test_user, mock, AttemptStatus.COMPLETED)
        leftover = await add_attempt(db_session, test_user, mock, AttemptStatus.IN_PROGRESS)

        response = await client.post(
            "/api/v1/attempts",
            headers=auth_headers(user_token),
            json={"test_id": mock.id, "access_code": LEGACY_CODE},
        )

        assert response.status_code == 409
        assert response.json()["detail"] == "You have already sat this mock test."
        await db_session.refresh(leftover)
        assert leftover.status == AttemptStatus.ABANDONED

    async def test_a_run_from_before_the_mock_is_not_carried_in(
        self, client: AsyncClient, db_session: AsyncSession, test_user: User, user_token, mock_sat
    ):
        stale = await add_attempt(
            db_session, test_user, mock_sat, AttemptStatus.IN_PROGRESS,
            scope="rw_only", time_multiplier=2.0, mock=False,
        )

        started = await start(client, user_token, mock_sat.id)

        assert started["id"] != stale.id
        await db_session.refresh(stale)
        assert stale.status == AttemptStatus.ABANDONED
        attempt = await db_session.get(TestAttempt, started["id"])
        assert attempt.domain_breakdown["_config"]["mock"] is True
        assert attempt.domain_breakdown["_config"]["scope"] == "full"

    async def test_a_real_sitting_resumes_without_the_code(
        self, client: AsyncClient, test_user, user_token, mock_sat
    ):
        first = await start(client, user_token, mock_sat.id)

        again = await client.post(
            "/api/v1/attempts", headers=auth_headers(user_token), json={"test_id": mock_sat.id}
        )

        assert again.status_code == 201
        assert again.json()["id"] == first["id"]

    async def test_a_run_from_before_the_mock_can_be_abandoned(
        self, client: AsyncClient, db_session: AsyncSession, test_user: User, user_token, mock
    ):
        stale = await add_attempt(
            db_session, test_user, mock, AttemptStatus.IN_PROGRESS, scope="math_only", mock=False
        )
        sitting = await add_attempt(db_session, test_user, mock, AttemptStatus.IN_PROGRESS)

        stale_response = await client.post(
            f"/api/v1/attempts/{stale.id}/abandon", headers=auth_headers(user_token)
        )
        sitting_response = await client.post(
            f"/api/v1/attempts/{sitting.id}/abandon", headers=auth_headers(user_token)
        )

        assert stale_response.status_code == 200
        assert sitting_response.status_code == 409


class TestMockModeSwitch:
    async def test_stays_a_mock_once_started(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_user: User,
        test_admin,
        admin_token,
        mock,
    ):
        await add_attempt(db_session, test_user, mock, AttemptStatus.IN_PROGRESS)

        response = await client.patch(
            f"/api/v1/tests/{mock.id}", headers=auth_headers(admin_token), json={"is_mock": False}
        )

        assert response.status_code == 409
        await db_session.refresh(mock)
        assert mock.is_mock is True
        delete = await client.delete(f"/api/v1/tests/{mock.id}", headers=auth_headers(admin_token))
        assert delete.status_code == 409

    async def test_an_unlaunched_mock_can_be_switched_off(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token, mock
    ):
        # A launched one stays a mock even before anyone enters (test_mock_queue.py)
        mock.mock_status = "draft"
        await db_session.commit()

        response = await client.patch(
            f"/api/v1/tests/{mock.id}", headers=auth_headers(admin_token), json={"is_mock": False}
        )

        assert response.status_code == 200
        assert response.json()["is_mock"] is False


class TestAnalyticsHold:
    async def test_domain_tallies_wait_for_the_release(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_user,
        user_token,
        test_admin,
        admin_token,
        mock_sat,
    ):
        await sit_whole_test(client, user_token, mock_sat.id)

        async def domains() -> list:
            refreshed = await client.post(
                "/api/v1/analytics/me/refresh", headers=auth_headers(user_token)
            )
            assert refreshed.status_code == 200, refreshed.text
            response = await client.get(
                "/api/v1/analytics/me/domain-performance", headers=auth_headers(user_token)
            )
            assert response.status_code == 200
            return response.json()

        assert await domains() == []

        await set_status(client, admin_token, mock_sat.id, "expired")
        assert await domains() == []

        assert (await release(client, admin_token, mock_sat.id)).status_code == 200
        released = await domains()
        assert released
        assert all(d["total"] > 0 for d in released)
