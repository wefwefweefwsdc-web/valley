"""
Tests for score-report certificates: signed IDs, eligibility, percentiles and the
public verification endpoint.
"""

import base64
import hashlib
import hmac
import re
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.security import create_access_token
from app.models import Test, TestAttempt, User
from app.models.enums import AttemptStatus, TestType, UserRole
from app.services.certificate_ids import _tag, make_certificate_id, parse_certificate_id
from app.services.score_report_service import percentile
from tests.conftest import auth_headers

ID_FORMAT = re.compile(r"SV-[1-9A-Z][0-9A-Z]*-[A-Z2-7]{10}")
BASE = datetime(2026, 9, 1, 9, 0, tzinfo=UTC)
PUBLIC_FIELDS = {
    "certificate_id",
    "student_name",
    "test_title",
    "issued_at",
    "total_score",
    "reading_writing_score",
    "math_score",
}


@pytest_asyncio.fixture
async def session(db_session: AsyncSession) -> AsyncSession:
    # Production sessions don't autoflush; make the tests just as strict
    db_session.sync_session.autoflush = False
    return db_session


@pytest_asyncio.fixture
async def mock_test(session: AsyncSession) -> Test:
    test = Test(
        title="October Mock",
        test_type=TestType.FULL_TEST,
        is_published=True,
        is_mock=True,
        mock_code="OCT2026",
        mock_status="active",
    )
    session.add(test)
    await session.commit()
    return test


async def make_student(session: AsyncSession, email: str, full_name: str | None = None) -> User:
    user = User(
        email=email,
        password_hash="x",
        full_name=full_name,
        role=UserRole.STUDENT,
        is_active=True,
        is_verified=True,
    )
    session.add(user)
    await session.commit()
    return user


def token_for(user: User) -> str:
    return create_access_token(subject=user.id, additional_claims={"role": "student"})


async def add_attempt(
    session: AsyncSession,
    user: User,
    test: Test,
    rw: int | None = 600,
    math: int | None = 600,
    status: AttemptStatus = AttemptStatus.COMPLETED,
    scope: str = "full",
    minutes: int = 0,
    mock: bool = True,
    time_multiplier: float = 1.0,
) -> TestAttempt:
    """An attempt finished `minutes` after BASE, with the metadata start_test records.

    mock says whether the test was a mock when the attempt started.
    """
    at = BASE + timedelta(minutes=minutes)
    attempt = TestAttempt(
        user_id=user.id,
        test_id=test.id,
        status=status,
        started_at=at - timedelta(hours=2),
        completed_at=at if status != AttemptStatus.IN_PROGRESS else None,
        reading_writing_scaled_score=rw,
        math_scaled_score=math,
        total_score=(rw or 0) + (math or 0) if (rw or math) else None,
        domain_breakdown={
            "_config": {"scope": scope, "mock": mock, "time_multiplier": time_multiplier}
        },
    )
    session.add(attempt)
    await session.commit()
    return attempt


async def get_report(client: AsyncClient, user: User, attempt: TestAttempt) -> dict | None:
    response = await client.get(
        f"/api/v1/attempts/{attempt.id}", headers=auth_headers(token_for(user))
    )
    assert response.status_code == 200
    return response.json()["score_report"]


# ===== Certificate IDs =====


class TestCertificateIds:
    @pytest.mark.parametrize("attempt_id", [1, 35, 36, 71, 12345, 2_147_483_647])
    def test_round_trip(self, attempt_id):
        certificate_id = make_certificate_id(attempt_id)
        assert ID_FORMAT.fullmatch(certificate_id)
        assert parse_certificate_id(certificate_id) == attempt_id
        # People retype these: case and surrounding whitespace don't matter
        assert parse_certificate_id(certificate_id.lower()) == attempt_id
        assert parse_certificate_id(f"  {certificate_id}\n") == attempt_id

    def test_format_matches_contract(self, monkeypatch):
        monkeypatch.setattr(settings, "certificate_secret", None)
        digest = hmac.new(
            settings.jwt_secret_key.encode(), b"sv-certificate:71", hashlib.sha256
        ).digest()
        assert make_certificate_id(71) == "SV-1Z-" + base64.b32encode(digest).decode()[:10]

    def test_certificate_secret_overrides_jwt_key(self, monkeypatch):
        monkeypatch.setattr(settings, "certificate_secret", None)
        signed_with_jwt_key = make_certificate_id(42)
        monkeypatch.setattr(settings, "certificate_secret", "a-different-secret")
        assert parse_certificate_id(signed_with_jwt_key) is None
        assert make_certificate_id(42) != signed_with_jwt_key
        assert parse_certificate_id(make_certificate_id(42)) == 42

    def test_any_single_character_change_invalidates(self):
        certificate_id = make_certificate_id(123456)
        alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ-_. "
        for i, original in enumerate(certificate_id):
            for replacement in alphabet:
                if replacement == original:
                    continue
                changed = certificate_id[:i] + replacement + certificate_id[i + 1 :]
                assert parse_certificate_id(changed) is None, changed
            # ...but lower-casing a character is not a change (parsing ignores case)
            lowered = certificate_id[:i] + original.lower() + certificate_id[i + 1 :]
            assert parse_certificate_id(lowered) == 123456, lowered
            # Dropping any character invalidates it too
            assert parse_certificate_id(certificate_id[:i] + certificate_id[i + 1 :]) is None

    def test_malformed_ids_are_rejected_without_raising(self):
        valid = make_certificate_id(71)
        tag = valid.rsplit("-", 1)[1]
        malformed = [
            "",
            "   ",
            "SV",
            "SV--",
            "SV-1Z-",
            f"SV-1Z-{tag[:-1]}",  # tag too short
            f"SV-1Z-{tag}A",  # tag too long
            f"XX-1Z-{tag}",
            f"SV-01Z-{tag}",  # leading zero: a second spelling of the same attempt
            f"SV-0-{_tag(0)}",
            f"SV-1Z-{tag.replace(tag[0], '1')}",  # 1 is not in the base32 alphabet
            f"SV-ZIK0ZK-{_tag(2_147_483_648)}",  # correctly signed, but past Postgres int4
            f"SV-ZZZZZZZ-{_tag(int('ZZZZZZZ', 36))}",
            "SV-" + "1" * 10_000 + f"-{tag}",
            "A" * 1_000_000,
            valid.replace("S", chr(0x405), 1),  # Cyrillic lookalike
            valid.replace("V", chr(0x1D20), 1),  # small capital V
            "\x00" + valid,
            None,
            71,
            valid.encode(),
        ]
        for value in malformed:
            assert parse_certificate_id(value) is None, repr(value)[:80]

    def test_make_rejects_out_of_range_ids(self):
        for attempt_id in (0, -1, 2_147_483_648):
            with pytest.raises(ValueError):
                make_certificate_id(attempt_id)

    def test_percentile_formula(self):
        population = list(range(1, 11))
        assert percentile(5, population) == 50
        assert percentile(1, population) == 10
        assert percentile(0, population) == 1  # clamped up from 0
        assert percentile(10, population) == 99  # clamped down from 100


# ===== Score report on GET /attempts/{id} =====


class TestScoreReport:
    async def test_completed_full_mock_gets_a_report(
        self, client: AsyncClient, session, test_user, mock_test
    ):
        attempt = await add_attempt(session, test_user, mock_test, rw=720, math=730)
        response = await client.get(
            f"/api/v1/attempts/{attempt.id}", headers=auth_headers(token_for(test_user))
        )
        assert response.status_code == 200
        data = response.json()
        assert data["is_mock"] is True
        assert data["test_type"] == "full_test"

        report = data["score_report"]
        assert report["certificate_id"] == make_certificate_id(attempt.id)
        assert report["student_name"] == "Test Student"
        assert report["test_title"] == "October Mock"
        assert report["issued_at"].startswith("2026-09-01T09:00:00")
        assert report["total_score"] == 1450
        assert report["reading_writing_score"] == 720
        assert report["math_score"] == 730
        # The mock is still open: cohort figures wait for the close
        assert report["takers_count"] == 0
        assert report["total_percentile"] is None
        assert report["reading_writing_percentile"] is None
        assert report["math_percentile"] is None

    async def test_student_name_falls_back_to_email(self, client: AsyncClient, session, mock_test):
        user = await make_student(session, "aziz.m@example.com", full_name="   ")
        attempt = await add_attempt(session, user, mock_test)
        report = await get_report(client, user, attempt)
        assert report["student_name"] == "aziz.m"

    async def test_no_report_unless_eligible(
        self, client: AsyncClient, session, test_user, mock_test, test_full_sat
    ):
        not_eligible = [
            await add_attempt(session, test_user, test_full_sat),  # not a mock
            await add_attempt(session, test_user, mock_test, rw=None, scope="math_only"),
            await add_attempt(session, test_user, mock_test, math=None, scope="rw_only"),
            await add_attempt(session, test_user, mock_test, scope="single_module"),
            await add_attempt(session, test_user, mock_test, math=None),
            await add_attempt(
                session, test_user, mock_test, rw=None, math=None, status=AttemptStatus.IN_PROGRESS
            ),
            await add_attempt(session, test_user, mock_test, status=AttemptStatus.ABANDONED),
            # Practised before the test became a mock
            await add_attempt(session, test_user, mock_test, mock=False),
            # Extended time is not a standard sitting
            await add_attempt(session, test_user, mock_test, time_multiplier=1.5),
        ]
        # Started before start_test recorded any metadata
        legacy = await add_attempt(session, test_user, mock_test)
        legacy.domain_breakdown = None
        await session.commit()
        not_eligible.append(legacy)

        for attempt in not_eligible:
            assert await get_report(client, test_user, attempt) is None, attempt.id

        full = await add_attempt(session, test_user, mock_test)
        assert (await get_report(client, test_user, full)) is not None

    async def test_real_mock_sitting_gets_a_verifiable_report(
        self, client: AsyncClient, session, test_user, user_token, test_full_sat
    ):
        test_full_sat.is_mock = True
        test_full_sat.mock_code = "OCT2026"
        test_full_sat.mock_status = "active"
        await session.commit()
        headers = auth_headers(user_token)
        # A mock with no queue lets the student in on joining
        joined = await client.post("/api/v1/mock/join", headers=headers, json={"code": "oct2026"})
        assert joined.status_code == 200, joined.text

        start = await client.post(
            "/api/v1/attempts",
            headers=headers,
            # The scope's case doesn't matter, and the code is typed in lower case
            json={
                "test_id": test_full_sat.id,
                "access_code": "oct2026",
                "config": {"scope": "FULL"},
            },
        )
        assert start.status_code == 201, start.text
        attempt_id = start.json()["id"]
        base = f"/api/v1/mock/{test_full_sat.id}"

        # The student sits it on the exam page, cutting the break short
        paper = (await client.get(f"{base}/paper", headers=headers)).json()
        submitted_modules = 0
        while paper["phase"] != "finished":
            if paper["phase"] == "break":
                paper = (await client.post(f"{base}/end-break", headers=headers)).json()
            assert paper["phase"] == "module", paper
            saved = await client.put(
                f"{base}/answers",
                headers=headers,
                json={
                    "step": paper["step"],
                    "answers": {str(q["position"]): "B" for q in paper["questions"]},
                },
            )
            assert saved.status_code == 200, saved.text
            submitted = await client.post(
                f"{base}/submit", headers=headers, params={"step": paper["step"]}
            )
            assert submitted.status_code == 200, submitted.text
            submitted_modules += 1
            paper = submitted.json()
        assert submitted_modules == 4
        assert paper["attempt_id"] == attempt_id
        # The test client's get_db doesn't commit after each request like the real one does
        await session.commit()

        detail = await client.get(f"/api/v1/attempts/{attempt_id}", headers=headers)
        assert detail.status_code == 200
        report = detail.json()["score_report"]
        assert report is not None
        assert report["takers_count"] == 0  # still open

        verified = await client.get(f"/api/v1/certificates/{report['certificate_id']}")
        assert verified.status_code == 200
        assert verified.json()["total_score"] == report["total_score"]

    async def test_real_attempt_detail_and_module_results(
        self, client: AsyncClient, test_user, user_token, test_full_sat
    ):
        start = await client.post(
            "/api/v1/attempts",
            headers=auth_headers(user_token),
            params={"test_id": test_full_sat.id},
        )
        attempt_id = start.json()["id"]
        module_id = start.json()["current_module_id"]
        module = await client.get(
            f"/api/v1/attempts/{attempt_id}/current-module", headers=auth_headers(user_token)
        )
        answers = [
            {"question_id": q["id"], "answer": "B", "time_spent_seconds": 10, "is_flagged": False}
            for q in module.json()["questions"]
        ]
        submitted = await client.post(
            f"/api/v1/attempts/{attempt_id}/submit-module",
            headers=auth_headers(user_token),
            json={"module_id": module_id, "answers": answers, "time_spent_seconds": 600},
        )
        assert submitted.status_code == 200

        response = await client.get(
            f"/api/v1/attempts/{attempt_id}", headers=auth_headers(user_token)
        )
        assert response.status_code == 200
        data = response.json()
        assert data["is_mock"] is False
        assert data["test_type"] == "full_test"
        assert data["score_report"] is None
        assert len(data["module_results"]) == 1
        result = data["module_results"][0]
        assert result["module_id"] == module_id
        assert result["section"] == "reading_writing"
        assert result["module_type"] == "module_1"
        assert result["correct_count"] == result["total_count"] == len(answers)


# ===== Percentiles =====


class TestPercentiles:
    @pytest_asyncio.fixture(autouse=True)
    async def _mock_closed(self, session, mock_test):
        # Percentiles are held until a mock closes and its review is released (D3)
        mock_test.mock_status = "expired"
        mock_test.review_released = True
        await session.commit()

    async def test_held_until_the_review_is_released(
        self, client: AsyncClient, session, mock_test
    ):
        users = [await make_student(session, f"h{i}@example.com") for i in range(10)]
        attempts = [
            await add_attempt(session, user, mock_test, rw=300 + 50 * i, math=500, minutes=i)
            for i, user in enumerate(users)
        ]
        mock_test.mock_status = "active"
        mock_test.review_released = False
        await session.commit()

        report = await get_report(client, users[4], attempts[4])
        assert report["total_percentile"] is None
        assert report["reading_writing_percentile"] is None
        assert report["math_percentile"] is None

        # Closed but not released: still held
        mock_test.mock_status = "expired"
        await session.commit()
        report = await get_report(client, users[4], attempts[4])
        assert report["total_percentile"] is None

        mock_test.review_released = True
        await session.commit()
        report = await get_report(client, users[4], attempts[4])
        assert report["total_percentile"] == 50

    async def test_held_while_open_even_when_the_review_opens_at_hand_in(
        self, client: AsyncClient, session, mock_test
    ):
        # Each finisher would otherwise move everyone's figures and give away their score
        users = [await make_student(session, f"r{i}@example.com") for i in range(10)]
        attempts = [
            await add_attempt(session, user, mock_test, rw=300 + 50 * i, math=500, minutes=i)
            for i, user in enumerate(users)
        ]
        mock_test.mock_status = "active"
        mock_test.review_released = False
        mock_test.review_on_submit = True
        await session.commit()

        report = await get_report(client, users[4], attempts[4])
        assert report["takers_count"] == 0
        assert report["total_percentile"] is None
        assert report["reading_writing_percentile"] is None
        assert report["math_percentile"] is None
        response = await client.get(
            f"/api/v1/attempts/{attempts[4].id}", headers=auth_headers(token_for(users[4]))
        )
        assert response.json()["percentile"] is None

        mock_test.mock_status = "expired"
        await session.commit()
        report = await get_report(client, users[4], attempts[4])
        assert report["takers_count"] == 10
        assert report["total_percentile"] == 50

    async def test_hidden_with_nine_takers(self, client: AsyncClient, session, mock_test):
        users = [await make_student(session, f"s{i}@example.com") for i in range(9)]
        attempts = [
            await add_attempt(session, user, mock_test, rw=300 + 50 * i, math=500, minutes=i)
            for i, user in enumerate(users)
        ]
        report = await get_report(client, users[4], attempts[4])
        assert report["takers_count"] == 9
        assert report["total_percentile"] is None
        assert report["reading_writing_percentile"] is None
        assert report["math_percentile"] is None

    async def test_correct_with_ten_takers(self, client: AsyncClient, session, mock_test):
        # (rw, math); the student we look at is the first one
        scores = [
            (600, 500),
            (200, 200),
            (300, 300),
            (400, 400),
            (500, 500),
            (550, 600),
            (600, 650),
            (700, 700),
            (750, 750),
            (800, 800),
        ]
        users, attempts = [], []
        for i, (rw, math) in enumerate(scores):
            user = await make_student(session, f"p{i}@example.com")
            users.append(user)
            attempts.append(
                await add_attempt(session, user, mock_test, rw=rw, math=math, minutes=i)
            )

        report = await get_report(client, users[0], attempts[0])
        assert report["takers_count"] == 10
        # totals 1100 | 400 600 800 1000 1150 1250 1400 1500 1600 -> 5 of 10 at or below
        assert report["total_percentile"] == 50
        # rw 600 | 200 300 400 500 550 600 700 750 800 -> 7 of 10
        assert report["reading_writing_percentile"] == 70
        # math 500 | 200 300 400 500 600 650 700 750 800 -> 5 of 10
        assert report["math_percentile"] == 50

        lowest = await get_report(client, users[1], attempts[1])
        assert lowest["total_percentile"] == 10
        highest = await get_report(client, users[9], attempts[9])
        assert highest["total_percentile"] == 99  # 100 is clamped

    async def test_only_each_students_first_eligible_attempt_counts(
        self, client: AsyncClient, session, mock_test
    ):
        me = await make_student(session, "me@example.com")
        first = await add_attempt(session, me, mock_test, rw=600, math=600, minutes=10)  # 1200
        retake = await add_attempt(session, me, mock_test, rw=500, math=500, minutes=500)  # 1000

        for i in range(9):
            other = await make_student(session, f"o{i}@example.com")
            # Earlier attempts that are not eligible must not become their "first"
            await add_attempt(session, other, mock_test, rw=800, math=800, scope="rw_only")
            await add_attempt(
                session, other, mock_test, rw=None, math=None, status=AttemptStatus.IN_PROGRESS
            )
            await add_attempt(session, other, mock_test, rw=500, math=500, minutes=20 + i)  # 1000
            # Retakes don't count, even one finished at the very same moment (higher id)
            await add_attempt(session, other, mock_test, rw=800, math=800, minutes=20 + i)
            await add_attempt(session, other, mock_test, rw=800, math=800, minutes=600)

        report = await get_report(client, me, retake)
        assert report["takers_count"] == 10
        # Population: my first 1200 + nine 1000s. My retake (1000) is at or above 9 of 10.
        assert report["total_percentile"] == 90
        assert report["reading_writing_percentile"] == 90
        assert report["math_percentile"] == 90

        report = await get_report(client, me, first)
        assert report["certificate_id"] == make_certificate_id(first.id)
        assert report["total_percentile"] == 99

    async def test_only_student_mock_sittings_count(
        self, client: AsyncClient, session, test_admin, test_teacher, mock_test
    ):
        me = await make_student(session, "me@example.com")
        mine = await add_attempt(session, me, mock_test, minutes=30)
        for i in range(8):
            other = await make_student(session, f"c{i}@example.com")
            await add_attempt(session, other, mock_test, minutes=i)
        # Not counted: a practice run before the test became a mock, an extended-time run,
        # and staff runs (an admin checking the mock skips the access code)
        outsider = await make_student(session, "practice@example.com")
        await add_attempt(session, outsider, mock_test, mock=False)
        slow = await make_student(session, "extended@example.com")
        await add_attempt(session, slow, mock_test, time_multiplier=1.5)
        await add_attempt(session, test_admin, mock_test)
        await add_attempt(session, test_teacher, mock_test)

        report = await get_report(client, me, mine)
        assert report["takers_count"] == 9
        assert report["total_percentile"] is None

        # A practice run earlier than the real sitting doesn't become the student's "first"
        await add_attempt(session, outsider, mock_test, rw=200, math=200, minutes=60)
        report = await get_report(client, me, mine)
        assert report["takers_count"] == 10
        assert report["total_percentile"] == 99


# ===== Public verification =====


class TestVerifyCertificate:
    async def test_valid_certificate_verifies_without_auth(
        self, client: AsyncClient, session, test_user, mock_test
    ):
        attempt = await add_attempt(session, test_user, mock_test, rw=720, math=730)
        certificate_id = make_certificate_id(attempt.id)

        response = await client.get(f"/api/v1/certificates/{certificate_id}")
        assert response.status_code == 200
        data = response.json()
        assert set(data) == PUBLIC_FIELDS  # no email, user id or percentiles
        assert data == {
            "certificate_id": certificate_id,
            "student_name": "Test Student",
            "test_title": "October Mock",
            "issued_at": data["issued_at"],
            "total_score": 1450,
            "reading_writing_score": 720,
            "math_score": 730,
        }
        assert test_user.email not in response.text

        # Retyped in lower case it still verifies, and the canonical ID comes back
        response = await client.get(f"/api/v1/certificates/{certificate_id.lower()}")
        assert response.status_code == 200
        assert response.json()["certificate_id"] == certificate_id

    async def test_forged_and_malformed_ids_404(
        self, client: AsyncClient, session, test_user, mock_test
    ):
        attempt = await add_attempt(session, test_user, mock_test)
        other = await add_attempt(session, test_user, mock_test, minutes=5)
        certificate_id = make_certificate_id(attempt.id)
        tag = certificate_id.rsplit("-", 1)[1]
        last = "A" if certificate_id[-1] != "A" else "B"

        bad_ids = [
            certificate_id[:-1] + last,  # tampered tag
            make_certificate_id(other.id).rsplit("-", 1)[0] + f"-{tag}",  # swapped number
            "garbage",
            "SV-1-AAAAAAAAAA",
            f"SV-ZZZZZZZ-{_tag(int('ZZZZZZZ', 36))}",  # past int4, must not reach the database
            "SV-" + "9" * 4000 + f"-{tag}",
            make_certificate_id(999_999),  # genuine signature, no such attempt
        ]
        for bad in bad_ids:
            response = await client.get(f"/api/v1/certificates/{bad}")
            assert response.status_code == 404, bad[:40]
            assert response.json() == {"detail": "Certificate not found"}

    async def test_ineligible_or_deleted_attempts_404(
        self, client: AsyncClient, session, test_user, mock_test, test_full_sat
    ):
        ineligible = [
            await add_attempt(session, test_user, test_full_sat),  # not a mock
            await add_attempt(session, test_user, mock_test, rw=None, scope="math_only"),
            await add_attempt(
                session, test_user, mock_test, rw=None, math=None, status=AttemptStatus.IN_PROGRESS
            ),
        ]
        for attempt in ineligible:
            response = await client.get(f"/api/v1/certificates/{make_certificate_id(attempt.id)}")
            assert response.status_code == 404
            assert response.json() == {"detail": "Certificate not found"}

        # Deleted
        attempt = await add_attempt(session, test_user, mock_test)
        certificate_id = make_certificate_id(attempt.id)
        assert (await client.get(f"/api/v1/certificates/{certificate_id}")).status_code == 200
        await session.delete(attempt)
        await session.commit()
        assert (await client.get(f"/api/v1/certificates/{certificate_id}")).status_code == 404

        # No longer eligible: the test stopped being a mock
        attempt = await add_attempt(session, test_user, mock_test)
        certificate_id = make_certificate_id(attempt.id)
        assert (await client.get(f"/api/v1/certificates/{certificate_id}")).status_code == 200
        mock_test.is_mock = False
        await session.commit()
        assert (await client.get(f"/api/v1/certificates/{certificate_id}")).status_code == 404

    async def test_old_pdf_certificate_route_is_gone(
        self, client: AsyncClient, session, test_user, mock_test
    ):
        attempt = await add_attempt(session, test_user, mock_test)
        response = await client.get(
            f"/api/v1/attempts/{attempt.id}/certificate", headers=auth_headers(token_for(test_user))
        )
        assert response.status_code == 404
