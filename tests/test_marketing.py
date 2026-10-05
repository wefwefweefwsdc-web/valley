"""
Tests for the student profile (onboarding form + test gate) and the marketing area.
"""

import csv
import io
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import create_access_token
from app.models import StudentProfile, Test, TestAttempt, User
from app.models.enums import AttemptStatus, TestType, UserRole
from app.models.referral import ReferralCampaign, TelegramUser
from tests.conftest import auth_headers

EXPORT_HEADER = (
    "id,full_name,email,phone,father_phone,mother_phone,goal,target_score,universities,"
    "parents_goals,lead_source,marketing_status,marketing_notes,best_score,attempts_count,"
    "last_contacted_at,created_at"
)

VALID_PROFILE = {
    "father_phone": "+998 90 111 22 33",
    "mother_phone": None,
    "goal": "  Study economics abroad  ",
    "target_score": 1450,
    "university_preferences": ["NYU Abu Dhabi", " nyu abu dhabi ", "Westminster"],
    "parents_goals": "A scholarship",
    "lead_source": "instagram",
}


@pytest_asyncio.fixture
async def session(db_session: AsyncSession) -> AsyncSession:
    # Production sessions don't autoflush; make the tests just as strict
    db_session.sync_session.autoflush = False
    return db_session


async def make_student(
    session: AsyncSession, email: str, profile: dict | None = None, **fields
) -> User:
    user = User(
        email=email,
        password_hash="x",
        full_name=fields.pop("full_name", email.split("@")[0].title()),
        role=fields.pop("role", UserRole.STUDENT),
        is_active=True,
        is_verified=True,
        **fields,
    )
    session.add(user)
    await session.flush()
    if profile is not None:
        session.add(StudentProfile(user_id=user.id, **profile))
    await session.commit()
    return user


def token_for(user: User) -> str:
    return create_access_token(subject=user.id, additional_claims={"role": user.role.value})


@pytest_asyncio.fixture
async def mock_test(session: AsyncSession) -> Test:
    test = Test(title="Practice 1", test_type=TestType.FULL_TEST, is_published=True)
    session.add(test)
    await session.commit()
    return test


async def add_attempt(
    session: AsyncSession, user: User, test: Test, score: int | None, minutes_ago: int = 0
) -> TestAttempt:
    started = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    attempt = TestAttempt(
        user_id=user.id,
        test_id=test.id,
        status=AttemptStatus.COMPLETED if score else AttemptStatus.IN_PROGRESS,
        started_at=started,
        completed_at=started if score else None,
        total_score=score,
        reading_writing_scaled_score=score // 2 if score else None,
        math_scaled_score=score // 2 if score else None,
    )
    session.add(attempt)
    await session.commit()
    return attempt


# ===== Access =====


class TestAccess:
    async def test_staff_without_marketing_role_forbidden(
        self, client: AsyncClient, admin_token, teacher_token, user_token
    ):
        for token in (admin_token, teacher_token, user_token):
            for url in ["/api/v1/marketing/overview", "/api/v1/marketing/students"]:
                r = await client.get(url, headers=auth_headers(token))
                assert r.status_code == 403, url

    async def test_marketing_and_super_admin_allowed(
        self, client: AsyncClient, marketing_token, super_admin_token, test_user
    ):
        for token in (marketing_token, super_admin_token):
            h = auth_headers(token)
            for url in [
                "/api/v1/marketing/overview",
                "/api/v1/marketing/students",
                "/api/v1/marketing/students/export.csv",
                f"/api/v1/marketing/students/{test_user.id}",
            ]:
                r = await client.get(url, headers=h)
                assert r.status_code == 200, url

    async def test_anonymous(self, client: AsyncClient):
        r = await client.get("/api/v1/marketing/overview")
        assert r.status_code in (401, 403)


# ===== The student's own profile =====


class TestProfile:
    async def test_get_completed_profile(self, client: AsyncClient, user_token):
        r = await client.get("/api/v1/profile", headers=auth_headers(user_token))
        assert r.status_code == 200
        body = r.json()
        assert body["phone"] == "+998901234567"
        assert body["father_phone"] == "+998901112233"
        assert body["university_preferences"] == ["NYU Abu Dhabi"]
        assert body["is_complete"] is True
        assert body["completed_at"] is not None

    async def test_get_empty_profile(self, client: AsyncClient, session):
        student = await make_student(session, "fresh@test.com", phone="+998935550000")
        r = await client.get("/api/v1/profile", headers=auth_headers(token_for(student)))
        assert r.status_code == 200
        assert r.json() == {
            "phone": "+998935550000",
            "father_phone": None,
            "mother_phone": None,
            "goal": None,
            "target_score": None,
            "university_preferences": [],
            "parents_goals": None,
            "lead_source": None,
            "completed_at": None,
            "is_complete": False,
        }

    async def test_put_completes_profile(self, client: AsyncClient, session):
        student = await make_student(session, "fresh@test.com", phone="+998935550000")
        h = auth_headers(token_for(student))
        me = (await client.get("/api/v1/users/me", headers=h)).json()
        assert me["profile_completed"] is False

        r = await client.put("/api/v1/profile", json=VALID_PROFILE, headers=h)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["is_complete"] is True
        assert body["father_phone"] == "+998901112233"
        assert body["goal"] == "Study economics abroad"
        assert body["university_preferences"] == ["NYU Abu Dhabi", "Westminster"]
        assert body["phone"] == "+998935550000"
        first_completed = body["completed_at"]
        await session.commit()

        me = (await client.get("/api/v1/users/me", headers=h)).json()
        assert me["profile_completed"] is True

        r = await client.put(
            "/api/v1/profile", json={**VALID_PROFILE, "target_score": 1500}, headers=h
        )
        assert r.json()["target_score"] == 1500
        # SQLite drops the UTC marker on a reload; the instant is what matters
        assert r.json()["completed_at"].rstrip("Z") == first_completed.rstrip("Z")

        profile = await session.scalar(
            select(StudentProfile).where(StudentProfile.user_id == student.id)
        )
        assert profile.updated_by_id == student.id

    async def test_phone_required_when_account_has_none(self, client: AsyncClient, session):
        student = await make_student(session, "nophone@test.com")
        h = auth_headers(token_for(student))

        r = await client.put("/api/v1/profile", json=VALID_PROFILE, headers=h)
        assert r.status_code == 422
        assert r.json()["detail"][0]["loc"] == ["body", "phone"]

        r = await client.put(
            "/api/v1/profile", json={**VALID_PROFILE, "phone": "998 91 000 11 22"}, headers=h
        )
        assert r.status_code == 200
        assert r.json()["phone"] == "+998910001122"
        await session.commit()
        await session.refresh(student)
        assert student.phone == "+998910001122"

    @pytest.mark.parametrize(
        ("change", "message"),
        [
            ({"father_phone": None, "mother_phone": None}, "at least one parent"),
            ({"father_phone": "", "mother_phone": "  "}, "at least one parent"),
            ({"target_score": 1455}, "multiple of 10"),
            ({"target_score": 1610}, "less than or equal to 1600"),
            ({"target_score": 390}, "greater than or equal to 400"),
            ({"university_preferences": [f"Uni {i}" for i in range(6)]}, "at most 5"),
            ({"university_preferences": []}, "at least 1"),
            ({"university_preferences": ["x" * 121]}, "at most 120"),
            ({"father_phone": "12345"}, "valid phone number"),
            ({"mother_phone": "+1 abc"}, "valid phone number"),
            ({"phone": "0000"}, "valid phone number"),
            ({"goal": "   "}, "at least 1"),
            ({"goal": "x" * 501}, "at most 500"),
            ({"parents_goals": "x" * 1001}, "at most 1000"),
            ({"lead_source": "billboard"}, "Input should be"),
        ],
    )
    async def test_validation(self, client: AsyncClient, user_token, change: dict, message: str):
        r = await client.put(
            "/api/v1/profile", json={**VALID_PROFILE, **change}, headers=auth_headers(user_token)
        )
        assert r.status_code == 422
        assert any(message in err["msg"] for err in r.json()["detail"]), r.json()

    async def test_mother_phone_alone_is_enough(self, client: AsyncClient, user_token):
        r = await client.put(
            "/api/v1/profile",
            json={**VALID_PROFILE, "father_phone": None, "mother_phone": "(90) 123 45 67"},
            headers=auth_headers(user_token),
        )
        assert r.status_code == 422  # no country code
        r = await client.put(
            "/api/v1/profile",
            json={**VALID_PROFILE, "father_phone": None, "mother_phone": "+998 (90) 123-45-67"},
            headers=auth_headers(user_token),
        )
        assert r.status_code == 200
        assert r.json()["mother_phone"] == "+998901234567"
        assert r.json()["father_phone"] is None


# ===== The test gate =====


class TestProfileGate:
    async def test_student_without_profile_blocked(
        self, client: AsyncClient, session, mock_test
    ):
        student = await make_student(session, "fresh@test.com", phone="+998935550000")
        r = await client.post(
            "/api/v1/attempts",
            params={"test_id": mock_test.id},
            headers=auth_headers(token_for(student)),
        )
        assert r.status_code == 403
        assert r.json() == {
            "detail": {
                "code": "profile_incomplete",
                "message": "Complete your profile before starting a test.",
            }
        }

    async def test_incomplete_profile_row_blocked(self, client: AsyncClient, session, mock_test):
        student = await make_student(
            session, "half@test.com", profile={"marketing_status": "contacted"}
        )
        r = await client.post(
            "/api/v1/attempts",
            params={"test_id": mock_test.id},
            headers=auth_headers(token_for(student)),
        )
        assert r.status_code == 403
        assert r.json()["detail"]["code"] == "profile_incomplete"

    async def test_resume_in_progress_attempt_still_works(
        self, client: AsyncClient, session, mock_test
    ):
        student = await make_student(session, "fresh@test.com")
        attempt = await add_attempt(session, student, mock_test, score=None)
        other = Test(title="Practice 2", test_type=TestType.FULL_TEST, is_published=True)
        session.add(other)
        await session.commit()
        h = auth_headers(token_for(student))

        r = await client.post("/api/v1/attempts", params={"test_id": mock_test.id}, headers=h)
        assert r.status_code == 201
        assert r.json()["id"] == attempt.id

        r = await client.post("/api/v1/attempts", params={"test_id": other.id}, headers=h)
        assert r.status_code == 403

    async def test_completed_profile_passes(
        self, client: AsyncClient, test_user, user_token, test_full_sat
    ):
        r = await client.post(
            "/api/v1/attempts",
            params={"test_id": test_full_sat.id},
            headers=auth_headers(user_token),
        )
        assert r.status_code == 201

    async def test_staff_never_gated(
        self, client: AsyncClient, teacher_token, admin_token, super_admin_token, test_full_sat
    ):
        for token in (teacher_token, admin_token, super_admin_token):
            r = await client.post(
                "/api/v1/attempts",
                params={"test_id": test_full_sat.id},
                headers=auth_headers(token),
            )
            assert r.status_code == 201, r.text


# ===== Marketing students list, export, detail, edit =====


@pytest_asyncio.fixture
async def students(session: AsyncSession, mock_test: Test) -> dict[str, User]:
    now = datetime.now(UTC)
    ali = await make_student(
        session,
        "ali@test.com",
        full_name="Ali Karimov",
        phone="+998901234567",
        created_at=now - timedelta(days=3),
        profile={
            "father_phone": "+998911112233",
            "goal": "Medicine",
            "target_score": 1500,
            "university_preferences": ["NYU Abu Dhabi"],
            "lead_source": "instagram",
            "marketing_status": "contacted",
            "last_contacted_at": now - timedelta(days=1),
            "completed_at": now,
        },
    )
    bona = await make_student(
        session,
        "bona@test.com",
        full_name="Bona Aliyeva",
        phone="+998935550000",
        created_at=now - timedelta(days=20),
        profile={
            "mother_phone": "+998977770011",
            "goal": "Engineering",
            "target_score": 1350,
            "university_preferences": ["nyu abu dhabi", "Inha"],
            "lead_source": "telegram",
            "marketing_status": "interested",
            "completed_at": now,
        },
    )
    cyrus = await make_student(
        session, "cyrus@test.com", full_name="Cyrus", created_at=now - timedelta(days=40)
    )
    await make_student(session, "teacher2@test.com", role=UserRole.TEACHER)
    await add_attempt(session, ali, mock_test, 1300, minutes_ago=30)
    await add_attempt(session, ali, mock_test, 1420, minutes_ago=20)
    await add_attempt(session, cyrus, mock_test, None)
    return {"ali": ali, "bona": bona, "cyrus": cyrus}


async def list_emails(client: AsyncClient, token: str, **params) -> list[str]:
    r = await client.get("/api/v1/marketing/students", params=params, headers=auth_headers(token))
    assert r.status_code == 200, r.text
    return [item["email"] for item in r.json()["items"]]


class TestStudentList:
    async def test_items_and_stats(self, client: AsyncClient, marketing_token, students):
        r = await client.get("/api/v1/marketing/students", headers=auth_headers(marketing_token))
        body = r.json()
        assert body["total"] == 3  # the teacher is not listed
        assert body["page"] == 1 and body["page_size"] == 25 and body["total_pages"] == 1
        ali = body["items"][0]
        assert ali["email"] == "ali@test.com"  # newest first by default
        assert ali["phone"] == "+998901234567"
        assert ali["father_phone"] == "+998911112233"
        assert ali["best_score"] == 1420
        assert ali["attempts_count"] == 2
        assert ali["profile_completed"] is True
        assert ali["marketing_status"] == "contacted"
        cyrus = body["items"][2]
        assert cyrus["marketing_status"] == "new"
        assert cyrus["profile_completed"] is False
        assert cyrus["best_score"] is None
        assert cyrus["attempts_count"] == 1
        assert cyrus["university_preferences"] == []

    async def test_filters(self, client: AsyncClient, marketing_token, students):
        t = marketing_token
        assert await list_emails(client, t, status="new") == ["cyrus@test.com"]
        assert await list_emails(client, t, status="interested") == ["bona@test.com"]
        assert await list_emails(client, t, profile="incomplete") == ["cyrus@test.com"]
        assert await list_emails(client, t, profile="complete") == ["ali@test.com", "bona@test.com"]
        assert await list_emails(client, t, min_target=1400) == ["ali@test.com"]
        assert await list_emails(client, t, max_target=1400) == ["bona@test.com"]

    @pytest.mark.parametrize(
        ("search", "expected"),
        [
            ("aliyeva", ["bona@test.com"]),
            ("ALI", ["ali@test.com", "bona@test.com"]),
            ("cyrus@", ["cyrus@test.com"]),
            ("90 123-45", ["ali@test.com"]),  # own phone, typed with spaces
            ("977770011", ["bona@test.com"]),  # mother's phone
            ("+998911112233", ["ali@test.com"]),  # father's phone
            ("nobody", []),
            ("ali1234", []),  # digits inside a name/email are not a phone search
        ],
    )
    async def test_search(
        self, client: AsyncClient, marketing_token, students, search: str, expected: list[str]
    ):
        assert await list_emails(client, marketing_token, search=search) == expected

    @pytest.mark.parametrize(
        ("sort", "expected"),
        [
            ("-created_at", ["ali", "bona", "cyrus"]),
            ("created_at", ["cyrus", "bona", "ali"]),
            ("name", ["ali", "bona", "cyrus"]),
            ("-target_score", ["ali", "bona", "cyrus"]),
            ("target_score", ["bona", "ali", "cyrus"]),
            ("-best_score", ["ali", "cyrus", "bona"]),
            ("-last_contacted_at", ["ali", "cyrus", "bona"]),
        ],
    )
    async def test_sort(
        self, client: AsyncClient, marketing_token, students, sort: str, expected: list[str]
    ):
        emails = await list_emails(client, marketing_token, sort=sort)
        # Ties (nulls) fall back to newest id first
        assert emails == [f"{name}@test.com" for name in expected]

    async def test_paging(self, client: AsyncClient, marketing_token, students):
        h = auth_headers(marketing_token)
        r = await client.get(
            "/api/v1/marketing/students", params={"page": 2, "page_size": 2}, headers=h
        )
        body = r.json()
        assert body["total"] == 3 and body["total_pages"] == 2 and body["page"] == 2
        assert [item["email"] for item in body["items"]] == ["cyrus@test.com"]

    @pytest.mark.parametrize(
        "params",
        [
            {"status": "hot"},
            {"profile": "done"},
            {"sort": "-name"},
            {"page_size": 101},
            {"page": 0},
        ],
    )
    async def test_invalid_params(self, client: AsyncClient, marketing_token, params: dict):
        r = await client.get(
            "/api/v1/marketing/students", params=params, headers=auth_headers(marketing_token)
        )
        assert r.status_code == 422


    async def test_best_score_ignores_section_only_attempts(
        self, client: AsyncClient, session, marketing_token, students, mock_test
    ):
        # A math-only attempt's total (800 here) is a section score, not an SAT total
        started = datetime.now(UTC)
        session.add(
            TestAttempt(
                user_id=students["bona"].id,
                test_id=mock_test.id,
                status=AttemptStatus.COMPLETED,
                started_at=started,
                completed_at=started,
                total_score=800,
                reading_writing_scaled_score=None,
                math_scaled_score=800,
            )
        )
        await session.commit()
        r = await client.get("/api/v1/marketing/students", headers=auth_headers(marketing_token))
        bona = next(i for i in r.json()["items"] if i["email"] == "bona@test.com")
        assert bona["best_score"] is None
        assert bona["attempts_count"] == 1
        r = await client.get(
            f"/api/v1/marketing/students/{students['bona'].id}",
            headers=auth_headers(marketing_token),
        )
        assert r.json()["best_score"] is None


class TestExport:
    async def test_csv(self, client: AsyncClient, session, marketing_token, students):
        ali = students["ali"]
        ali.full_name = "=HYPERLINK(\"http://evil\")"
        profile = await session.scalar(
            select(StudentProfile).where(StudentProfile.user_id == ali.id)
        )
        profile.goal = "+1 more point"
        profile.marketing_notes = "@call back"
        profile.parents_goals = "-scholarship"
        profile.university_preferences = ["NYU Abu Dhabi", "Inha"]
        await session.commit()

        r = await client.get(
            "/api/v1/marketing/students/export.csv", headers=auth_headers(marketing_token)
        )
        assert r.status_code == 200
        assert r.headers["content-type"] == "text/csv; charset=utf-8"
        assert r.headers["content-disposition"] == 'attachment; filename="students.csv"'
        assert r.content.startswith(b"\xef\xbb\xbf")

        rows = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
        assert ",".join(rows[0]) == EXPORT_HEADER
        assert len(rows) == 4
        row = dict(zip(rows[0], rows[1], strict=True))
        assert row["email"] == "ali@test.com"
        assert row["full_name"] == "'=HYPERLINK(\"http://evil\")"
        assert row["goal"] == "'+1 more point"
        assert row["marketing_notes"] == "'@call back"
        assert row["parents_goals"] == "'-scholarship"
        assert row["phone"] == "'+998901234567"
        assert row["universities"] == "NYU Abu Dhabi; Inha"
        assert row["target_score"] == "1500"
        assert row["best_score"] == "1420"
        assert row["attempts_count"] == "2"
        assert row["marketing_status"] == "contacted"

        cyrus = dict(zip(rows[0], rows[3], strict=True))
        assert cyrus["target_score"] == "" and cyrus["best_score"] == ""
        assert cyrus["marketing_status"] == "new"

    async def test_csv_uses_list_filters(self, client: AsyncClient, marketing_token, students):
        r = await client.get(
            "/api/v1/marketing/students/export.csv",
            params={"status": "interested"},
            headers=auth_headers(marketing_token),
        )
        rows = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
        assert [row[2] for row in rows[1:]] == ["bona@test.com"]


class TestStudentDetail:
    async def test_detail(self, client: AsyncClient, session, marketing_token, students, mock_test):
        ali = students["ali"]
        for i in range(20):
            await add_attempt(session, ali, mock_test, 1000 + i * 10, minutes_ago=100 + i)

        r = await client.get(
            f"/api/v1/marketing/students/{ali.id}", headers=auth_headers(marketing_token)
        )
        assert r.status_code == 200
        body = r.json()
        assert body["attempts_count"] == 22
        assert body["best_score"] == 1420
        assert len(body["attempts"]) == 20
        newest = body["attempts"][0]
        assert newest["total_score"] == 1420
        assert newest["test_title"] == "Practice 1"
        assert newest["reading_writing_score"] == 710
        assert newest["status"] == "completed"
        assert body["goal"] == "Medicine"
        assert body["completed_at"] is not None
        assert body["referral"] is None
        assert body["updated_by_name"] is None

    async def test_not_a_student(self, client: AsyncClient, marketing_token, test_teacher):
        h = auth_headers(marketing_token)
        r = await client.get(f"/api/v1/marketing/students/{test_teacher.id}", headers=h)
        assert r.status_code == 404
        r = await client.get("/api/v1/marketing/students/999999", headers=h)
        assert r.status_code == 404
        r = await client.patch(
            f"/api/v1/marketing/students/{test_teacher.id}", json={"goal": "x"}, headers=h
        )
        assert r.status_code == 404

    async def test_referral(self, client: AsyncClient, session, marketing_token, test_user):
        campaign = ReferralCampaign(title="Invite", is_active=True, required_invites=3)
        session.add(campaign)
        await session.flush()
        referrer = TelegramUser(
            tg_id=1,
            username="ali_tg",
            ref_code="ALI1",
            campaign_id=campaign.id,
            user_id=test_user.id,
        )
        session.add(referrer)
        await session.flush()
        for i, state in enumerate(["counted", "counted", "pending", "revoked"]):
            session.add(
                TelegramUser(
                    tg_id=100 + i,
                    ref_code=f"F{i}",
                    campaign_id=campaign.id,
                    referred_by_id=referrer.id,
                    referral_status=state,
                )
            )
        await session.commit()

        r = await client.get(
            f"/api/v1/marketing/students/{test_user.id}", headers=auth_headers(marketing_token)
        )
        assert r.json()["referral"] == {
            "tg_username": "ali_tg",
            "invites_counted": 2,
            "status": None,
        }


class TestStudentUpdate:
    async def test_patch_creates_profile_and_records_editor(
        self, client: AsyncClient, session, marketing_token, test_marketing, students
    ):
        cyrus = students["cyrus"]
        r = await client.patch(
            f"/api/v1/marketing/students/{cyrus.id}",
            json={
                "phone": "998 90 000 00 01",
                "marketing_status": "enrolled",
                "marketing_notes": "Paid for the course",
                "last_contacted_at": "2026-09-20T10:00:00+05:00",
                "target_score": 1300,
                "university_preferences": None,
            },
            headers=auth_headers(marketing_token),
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["phone"] == "+998900000001"
        assert body["marketing_status"] == "enrolled"
        assert body["marketing_notes"] == "Paid for the course"
        assert body["target_score"] == 1300
        assert body["university_preferences"] == []
        assert body["last_contacted_at"].startswith("2026-09-20T05:00:00")
        assert body["updated_by_name"] == "Test Marketing"
        assert body["profile_completed"] is False  # a marketing edit doesn't complete it
        assert body["attempts_count"] == 1

        await session.commit()
        profile = await session.scalar(
            select(StudentProfile).where(StudentProfile.user_id == cyrus.id)
        )
        assert profile.updated_by_id == test_marketing.id
        assert profile.completed_at is None

    async def test_patch_keeps_completed_profile(
        self, client: AsyncClient, super_admin_token, test_super_admin, test_user
    ):
        r = await client.patch(
            f"/api/v1/marketing/students/{test_user.id}",
            json={"father_phone": None, "goal": "Law"},
            headers=auth_headers(super_admin_token),
        )
        assert r.status_code == 200
        body = r.json()
        assert body["father_phone"] is None  # partial: no parent phone needed
        assert body["goal"] == "Law"
        assert body["target_score"] == 1450  # untouched
        assert body["profile_completed"] is True
        assert body["updated_by_name"] == "Test Owner"

    @pytest.mark.parametrize(
        "body",
        [
            {"marketing_status": None},
            {"marketing_status": "hot"},
            {"marketing_notes": "x" * 5001},
            {"target_score": 1455},
            {"phone": "12345"},
            {"mother_phone": "abc"},
            {"university_preferences": [f"U{i}" for i in range(6)]},
            {"lead_source": "tv"},
        ],
    )
    async def test_patch_validation(
        self, client: AsyncClient, marketing_token, test_user, body: dict
    ):
        r = await client.patch(
            f"/api/v1/marketing/students/{test_user.id}",
            json=body,
            headers=auth_headers(marketing_token),
        )
        assert r.status_code == 422


# ===== Overview =====


class TestOverview:
    async def test_shape_and_numbers(self, client: AsyncClient, session, marketing_token, students):
        r = await client.get("/api/v1/marketing/overview", headers=auth_headers(marketing_token))
        assert r.status_code == 200
        body = r.json()
        assert set(body) == {
            "total_students",
            "profiles_completed",
            "completion_rate",
            "new_students_7d",
            "students_with_attempts",
            "avg_target_score",
            "status_funnel",
            "target_buckets",
            "top_universities",
            "lead_sources",
            "signups_by_week",
        }
        assert body["total_students"] == 3
        assert body["profiles_completed"] == 2
        assert body["completion_rate"] == 0.667
        assert body["new_students_7d"] == 1
        assert body["students_with_attempts"] == 2
        assert body["avg_target_score"] == 1425
        assert body["status_funnel"] == [
            {"status": "new", "count": 1},
            {"status": "contacted", "count": 1},
            {"status": "interested", "count": 1},
            {"status": "enrolled", "count": 0},
            {"status": "not_interested", "count": 0},
        ]
        assert body["target_buckets"] == [
            {"label": "1500-1600", "count": 1},
            {"label": "1400-1490", "count": 0},
            {"label": "1300-1390", "count": 1},
            {"label": "1200-1290", "count": 0},
            {"label": "Below 1200", "count": 0},
            {"label": "Not set", "count": 1},
        ]
        assert body["top_universities"] == [
            {"name": "NYU Abu Dhabi", "count": 2},
            {"name": "Inha", "count": 1},
        ]
        assert sorted(body["lead_sources"], key=lambda x: x["source"]) == [
            {"source": "instagram", "count": 1},
            {"source": "telegram", "count": 1},
            {"source": "unknown", "count": 1},
        ]

        weeks = body["signups_by_week"]
        assert len(weeks) == 8
        today = datetime.now(UTC).date()
        this_monday = today - timedelta(days=today.weekday())
        assert weeks[-1]["week_start"] == this_monday.isoformat()
        assert weeks[0]["week_start"] == (this_monday - timedelta(weeks=7)).isoformat()
        assert sum(w["count"] for w in weeks) == 3  # cyrus (40 days ago) is within 8 weeks

    async def test_empty(self, client: AsyncClient, marketing_token):
        body = (
            await client.get("/api/v1/marketing/overview", headers=auth_headers(marketing_token))
        ).json()
        assert body["total_students"] == 0
        assert body["completion_rate"] == 0.0
        assert body["avg_target_score"] is None
        assert body["top_universities"] == [] and body["lead_sources"] == []
        assert [s["count"] for s in body["status_funnel"]] == [0, 0, 0, 0, 0]
