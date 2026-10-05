"""Phase 5 of the mock brief: launch, join, the queue, start and close (R15, R16, R19, R20,
R30)."""

from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.endpoints.tests import MOCK_FOR_GOOD, PUBLISHED_FOR_GOOD
from app.core.security import create_access_token, hash_password
from app.main import app
from app.models import (
    AttemptAnswer,
    MockEntry,
    MockEvent,
    ModuleResult,
    Poll,
    Question,
    StudentProfile,
    Test,
    TestAttempt,
    TestModule,
    User,
)
from app.models.enums import (
    AttemptStatus,
    ModuleDifficulty,
    QuestionDifficulty,
    QuestionDomain,
    QuestionType,
    SATModule,
    SATSection,
    TestType,
    UserRole,
)
from app.services.mock_queue import (
    CLOSED_FOR_GOOD,
    JOIN_FIRST,
    LAUNCH_FIRST,
    NEEDS_CALL,
    NO_CALL,
    NO_OPEN_MOCK,
    NOT_OPEN,
)
from tests.conftest import auth_headers
from tests.test_mock_gate import hand_in_paper

RW, MATH = SATSection.READING_WRITING, SATSection.MATH
M1, M2 = SATModule.MODULE_1, SATModule.MODULE_2
STD, EASY, HARD = ModuleDifficulty.STANDARD, ModuleDifficulty.EASIER, ModuleDifficulty.HARDER
FULL_ROUTE = [
    (RW, M1, STD),
    (RW, M2, EASY),
    (RW, M2, HARD),
    (MATH, M1, STD),
    (MATH, M2, EASY),
    (MATH, M2, HARD),
]
SLOT_MINUTES = {RW: 32, MATH: 35}
# 32 + 32 + 35 + 35, plus the default 10-minute break
PAPER_MINUTES = 144
OPTIONS = [{"id": letter, "text": f"Option {letter}", "image_url": None} for letter in "ABCD"]
ZOOM = "https://us02web.zoom.us/j/1234567890"
SWITCHES_FIXED = "The queue and call settings are fixed once the mock is launched."

_password_hash: str | None = None


# === Setting up ===


async def build_paper(db: AsyncSession, *, slots=FULL_ROUTE, questions: int = 2, **fields) -> int:
    """A draft mock paper, each module `questions` long, every key B."""
    values = {
        "title": "Mock paper",
        "description": "A sitting",
        "test_type": TestType.FULL_TEST,
        "time_limit_minutes": PAPER_MINUTES,
        "is_published": False,
        "is_premium": False,
        "is_mock": True,
        "mock_status": "draft",
        "require_queue": True,
    }
    values.update(fields)
    test = Test(**values)
    db.add(test)
    await db.flush()
    for index, (section, module_name, difficulty) in enumerate(slots):
        module = TestModule(
            test_id=test.id,
            section=section,
            module=module_name,
            difficulty=difficulty,
            time_limit_minutes=SLOT_MINUTES[section],
            order_index=index,
        )
        db.add(module)
        await db.flush()
        for number in range(1, questions + 1):
            db.add(
                Question(
                    module_id=module.id,
                    question_number=number,
                    question_text=f"Question {number}",
                    question_type=QuestionType.MULTIPLE_CHOICE,
                    options=OPTIONS,
                    correct_answer=["B"],
                    difficulty=QuestionDifficulty.MEDIUM,
                    domain=(
                        QuestionDomain.INFORMATION_AND_IDEAS
                        if section == RW
                        else QuestionDomain.ALGEBRA
                    ),
                )
            )
    await db.commit()
    return test.id


async def make_student(db: AsyncSession, n: int, *, profile: bool = True) -> tuple[User, str]:
    global _password_hash
    if _password_hash is None:
        _password_hash = hash_password("Test1234!")
    user = User(
        email=f"sitter{n}@test.com",
        password_hash=_password_hash,
        full_name=f"Sitter {n}",
        phone=f"+9989000000{n:02d}",
        role=UserRole.STUDENT,
        is_active=True,
        is_verified=True,
    )
    db.add(user)
    await db.flush()
    if profile:
        db.add(
            StudentProfile(
                user_id=user.id,
                father_phone="+998901112233",
                goal="Study abroad",
                target_score=1400,
                university_preferences=["NYU Abu Dhabi"],
                completed_at=datetime.now(UTC),
            )
        )
    await db.commit()
    return user, create_access_token(subject=user.id, additional_claims={"role": "student"})


async def launch(client: AsyncClient, token: str, test_id: int, meeting_url: str | None = None):
    return await client.post(
        f"/api/v1/tests/{test_id}/launch",
        json={"meeting_url": meeting_url},
        headers=auth_headers(token),
    )


async def open_paper(
    client: AsyncClient,
    db: AsyncSession,
    admin_token: str,
    *,
    meeting_url: str | None = None,
    **fields,
) -> tuple[int, str]:
    """A launched paper: (test id, code)."""
    test_id = await build_paper(db, **fields)
    response = await launch(client, admin_token, test_id, meeting_url)
    assert response.status_code == 200, response.text
    return test_id, response.json()["mock_code"]


async def close(client: AsyncClient, token: str, test_id: int):
    return await client.post(f"/api/v1/tests/{test_id}/close", headers=auth_headers(token))


async def join(client: AsyncClient, token: str, code: str):
    return await client.post("/api/v1/mock/join", json={"code": code}, headers=auth_headers(token))


async def joined(client: AsyncClient, token: str, code: str) -> dict:
    response = await join(client, token, code)
    assert response.status_code == 200, response.text
    return response.json()


async def me(client: AsyncClient, token: str, test_id: int):
    return await client.get(f"/api/v1/mock/{test_id}/me", headers=auth_headers(token))


async def start(client: AsyncClient, token: str, test_id: int):
    return await client.post(f"/api/v1/mock/{test_id}/start", headers=auth_headers(token))


async def started(client: AsyncClient, token: str, test_id: int) -> dict:
    response = await start(client, token, test_id)
    assert response.status_code == 200, response.text
    return response.json()


async def act(client: AsyncClient, token: str, test_id: int, entry_id: int, action: str, **body):
    return await client.post(
        f"/api/v1/tests/{test_id}/entries/{entry_id}/{action}",
        json=body,
        headers=auth_headers(token),
    )


async def get_queue(client: AsyncClient, token: str, test_id: int, **params):
    return await client.get(
        f"/api/v1/tests/{test_id}/queue", params=params, headers=auth_headers(token)
    )


async def entry_of(db: AsyncSession, test_id: int, user_id: int) -> MockEntry:
    entry = (
        await db.execute(
            select(MockEntry)
            .where(MockEntry.test_id == test_id, MockEntry.user_id == user_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    return entry


async def events(db: AsyncSession, entry_id: int) -> list[tuple[str, int | None, str | None]]:
    rows = await db.execute(
        select(MockEvent.kind, MockEvent.actor_id, MockEvent.note)
        .where(MockEvent.entry_id == entry_id)
        .order_by(MockEvent.id)
    )
    return [tuple(row) for row in rows.all()]


async def fresh(db: AsyncSession, model, row_id: int):
    return await db.get(model, row_id, populate_existing=True)


def when(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


# === 1. Launch ===


class TestLaunch:
    async def test_launch_opens_a_draft(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token
    ):
        test_id = await build_paper(db_session)

        response = await launch(client, admin_token, test_id)

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["mock_status"] == "active"
        assert body["launched_at"] is not None
        assert body["mock_code"]
        assert body["notes"] == []
        test = await fresh(db_session, Test, test_id)
        assert test.is_published is True
        assert test.closed_at is None
        assert test.mock_code == body["mock_code"]

    async def test_a_paper_without_questions_cant_launch(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token
    ):
        test_id = await build_paper(db_session, questions=0)

        response = await launch(client, admin_token, test_id)

        assert response.status_code == 409
        assert response.json()["detail"].startswith("Can't launch yet: ")
        assert "The paper has no questions yet." in response.json()["detail"]
        assert (await fresh(db_session, Test, test_id)).mock_status == "draft"

    async def test_a_blocked_route_cant_launch(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token
    ):
        slots = [(RW, M1, STD), (RW, M2, HARD), *FULL_ROUTE[3:]]
        test_id = await build_paper(db_session, slots=slots)

        response = await launch(client, admin_token, test_id)

        assert response.status_code == 409
        assert "A harder Module 2 needs an easier Module 2 beside it." in response.json()["detail"]
        assert (await fresh(db_session, Test, test_id)).mock_status == "draft"

    async def test_a_partial_route_launches_with_its_note(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token
    ):
        test_id = await build_paper(db_session, slots=[(RW, M1, STD), *FULL_ROUTE[3:]])

        response = await launch(client, admin_token, test_id)

        assert response.status_code == 200, response.text
        notes = response.json()["notes"]
        assert len(notes) == 1
        assert "The section ends after Module 1." in notes[0]

    async def test_the_call_link_rules(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token
    ):
        with_call = await build_paper(db_session, require_call=True)
        without_call = await build_paper(db_session, require_call=False)

        missing = await launch(client, admin_token, with_call)
        assert missing.status_code == 409
        assert missing.json()["detail"] == NEEDS_CALL
        blank = await launch(client, admin_token, with_call, "   ")
        assert blank.status_code == 409

        unwanted = await launch(client, admin_token, without_call, ZOOM)
        assert unwanted.status_code == 422
        assert unwanted.json()["detail"] == NO_CALL

        for bad in (
            "http://zoom.us/j/1",
            "https://user:secret@zoom.us/j/1",
            "https://evil.com/j/1",
            "https://zoom.us.evil.com/j/1",
            "https://zoom.us:8443/j/1",
            # A browser opens both of these on evil.com
            "https://evil.com\\.zoom.us/j/1",
            "https://evil.com%5c.zoom.us/j/1",
            "javascript:alert(1)",
            "https://" + "a" * 490 + ".zoom.us/",
        ):
            response = await launch(client, admin_token, with_call, bad)
            assert response.status_code == 422, bad
        assert (await fresh(db_session, Test, with_call)).mock_status == "draft"

        good = await launch(client, admin_token, with_call, f"  {ZOOM}  ")
        assert good.status_code == 200, good.text
        assert good.json()["meeting_url"] == ZOOM
        for fine in (
            "https://meet.google.com/abc-defg-hij",
            "https://teams.microsoft.com/l/meetup-join/1",
            "https://zoom.us:443/j/2",
        ):
            response = await launch(client, admin_token, with_call, fine)
            assert response.status_code == 200, fine

    async def test_relaunching_an_open_paper_only_changes_the_link(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token
    ):
        test_id, code = await open_paper(
            client, db_session, admin_token, require_call=True, meeting_url=ZOOM
        )
        first = (await fresh(db_session, Test, test_id)).launched_at

        again = await launch(client, admin_token, test_id, "https://meet.google.com/xyz")

        assert again.status_code == 200, again.text
        assert again.json()["mock_status"] == "active"
        assert again.json()["mock_code"] == code
        test = await fresh(db_session, Test, test_id)
        assert test.meeting_url == "https://meet.google.com/xyz"
        assert test.launched_at == first
        assert test.mock_status == "active"

    async def test_a_closed_paper_stays_closed(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token
    ):
        test_id, _ = await open_paper(client, db_session, admin_token)
        assert (await close(client, admin_token, test_id)).status_code == 200

        response = await launch(client, admin_token, test_id)

        assert response.status_code == 409
        assert response.json()["detail"] == CLOSED_FOR_GOOD
        assert (await fresh(db_session, Test, test_id)).mock_status == "expired"

    async def test_a_draft_cant_close(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token
    ):
        test_id = await build_paper(db_session)

        response = await close(client, admin_token, test_id)

        assert response.status_code == 409
        assert response.json()["detail"] == LAUNCH_FIRST

    async def test_patch_mock_status_goes_through_launch_and_close(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token
    ):
        empty = await build_paper(db_session, questions=0)
        test_id = await build_paper(db_session)

        async def patch(paper_id: int, new_status: str):
            return await client.patch(
                f"/api/v1/tests/{paper_id}/mock-status",
                json={"status": new_status},
                headers=auth_headers(admin_token),
            )

        refused = await patch(empty, "active")
        assert refused.status_code == 409
        assert refused.json()["detail"].startswith("Can't launch yet: ")
        assert (await fresh(db_session, Test, empty)).mock_status == "draft"

        opened = await patch(test_id, "active")
        assert opened.status_code == 200, opened.text
        assert opened.json()["status"] == "active"
        test = await fresh(db_session, Test, test_id)
        assert test.is_published is True
        assert test.launched_at is not None

        back_to_draft = await patch(test_id, "draft")
        assert back_to_draft.status_code == 409

        closed = await patch(test_id, "expired")
        assert closed.status_code == 200, closed.text
        assert (await fresh(db_session, Test, test_id)).closed_at is not None

        for new_status in ("active", "draft"):
            reopened = await patch(test_id, new_status)
            assert reopened.status_code == 409
            assert reopened.json()["detail"] == CLOSED_FOR_GOOD
        assert (await fresh(db_session, Test, test_id)).mock_status == "expired"

    async def test_a_new_code_leaves_a_draft_a_draft(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
    ):
        test_id = await build_paper(db_session)

        response = await client.post(
            f"/api/v1/tests/{test_id}/generate-code", headers=auth_headers(admin_token)
        )

        assert response.status_code == 200, response.text
        test = await fresh(db_session, Test, test_id)
        assert test.mock_status == "draft"
        assert test.mock_code
        missed = await join(client, user_token, test.mock_code)
        assert missed.status_code == 404


# === 2. Join ===


class TestJoin:
    async def test_joining_again_returns_the_same_entry(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
    ):
        test_id, code = await open_paper(client, db_session, admin_token)

        first = await joined(client, user_token, code)
        # A double tap, typed with a dash and in lower case
        second = await joined(client, user_token, f"{code[:3]}-{code[3:]}".lower())

        assert second["display_id"] == first["display_id"]
        assert second["status"] == first["status"] == "waiting"
        count = await db_session.scalar(
            select(func.count()).select_from(MockEntry).where(MockEntry.test_id == test_id)
        )
        assert count == 1

    async def test_with_a_queue_the_student_waits(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
    ):
        test_id, code = await open_paper(
            client, db_session, admin_token, require_call=True, meeting_url=ZOOM
        )

        state = await joined(client, user_token, code)

        assert state["status"] == "waiting"
        assert state["people_ahead"] == 1
        assert state["decided_at"] is None
        assert state["meeting_url"] == ZOOM
        assert state["paper_status"] == "active"
        assert state["module_count"] == 4
        assert state["section_count"] == 2
        assert state["break_minutes"] == 10
        assert state["total_minutes"] == PAPER_MINUTES
        assert state["review_on_submit"] is False
        entry = await entry_of(db_session, test_id, test_user.id)
        assert entry.last_seen_at is not None
        assert await events(db_session, entry.id) == [("entered", test_user.id, None)]

    async def test_without_a_queue_the_student_is_let_in(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
    ):
        test_id, code = await open_paper(client, db_session, admin_token, require_queue=False)

        state = await joined(client, user_token, code)

        assert state["status"] == "approved"
        assert state["decided_at"] is not None
        assert state["people_ahead"] is None
        entry = await entry_of(db_session, test_id, test_user.id)
        assert entry.decided_by_id is None
        assert await events(db_session, entry.id) == [
            ("entered", test_user.id, None),
            ("approved", None, None),
        ]

    async def test_every_miss_gets_the_same_answer(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
    ):
        draft = await build_paper(db_session, mock_code="DRAFT2", is_published=True)
        closed, closed_code = await open_paper(client, db_session, admin_token)
        assert (await close(client, admin_token, closed)).status_code == 200
        db_session.add(Poll(title="Quick poll", access_code="PQRS23", created_by_id=test_admin.id))
        await db_session.commit()
        assert (await fresh(db_session, Test, draft)).mock_status == "draft"

        for code in ("ZZZZZZ", "DRAFT2", closed_code, "PQRS23", ""):
            response = await join(client, user_token, code)
            assert response.status_code == 404, code
            assert response.json() == {"detail": NO_OPEN_MOCK}
        assert await db_session.scalar(select(func.count()).select_from(MockEntry)) == 0

    async def test_an_incomplete_profile_cant_join(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token
    ):
        _, code = await open_paper(client, db_session, admin_token)
        _, token = await make_student(db_session, 1, profile=False)

        response = await join(client, token, code)

        assert response.status_code == 403
        assert response.json()["detail"]["code"] == "profile_incomplete"
        assert await db_session.scalar(select(func.count()).select_from(MockEntry)) == 0

    async def test_me_before_joining(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
        test_full_sat,
    ):
        test_id, _ = await open_paper(client, db_session, admin_token)

        assert (await me(client, user_token, test_id)).status_code == 404
        # Not a mock at all
        assert (await me(client, user_token, test_full_sat.id)).status_code == 404
        assert (await me(client, user_token, 999999)).status_code == 404


# === 3. Queue position ===


class TestQueuePosition:
    async def test_people_ahead_follows_join_order(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token
    ):
        test_id, code = await open_paper(client, db_session, admin_token)
        students = [await make_student(db_session, n) for n in range(1, 4)]
        for _, token in students:
            await joined(client, token, code)

        ahead = [(await me(client, token, test_id)).json()["people_ahead"] for _, token in students]
        assert ahead == [1, 2, 3]

        first = await entry_of(db_session, test_id, students[0][0].id)
        assert (await act(client, admin_token, test_id, first.id, "approve")).status_code == 200

        ahead = [(await me(client, token, test_id)).json()["people_ahead"] for _, token in students]
        assert ahead == [None, 1, 2]


# === 4. Staff actions ===


class TestStaffActions:
    async def test_approve_refuse_reopen(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
    ):
        test_id, code = await open_paper(client, db_session, admin_token)
        await joined(client, user_token, code)
        entry_id = (await entry_of(db_session, test_id, test_user.id)).id

        approved = await act(client, admin_token, test_id, entry_id, "approve")
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "approved"
        assert approved.json()["decided_at"] is not None
        again = await act(client, admin_token, test_id, entry_id, "approve")
        assert again.status_code == 200
        assert again.json()["status"] == "approved"

        refused = await act(
            client, admin_token, test_id, entry_id, "refuse", reason="  Camera off "
        )
        assert refused.status_code == 200, refused.text
        assert refused.json()["status"] == "refused"
        assert refused.json()["refusal_reason"] == "Camera off"
        state = (await me(client, user_token, test_id)).json()
        assert state["status"] == "refused"
        assert state["refusal_reason"] == "Camera off"
        assert (await act(client, admin_token, test_id, entry_id, "refuse")).status_code == 200

        wrong = await act(client, admin_token, test_id, entry_id, "approve")
        assert wrong.status_code == 409
        assert wrong.json()["detail"] == "This entry can't be let in: it is refused."

        reopened = await act(client, admin_token, test_id, entry_id, "reopen")
        assert reopened.status_code == 200, reopened.text
        assert reopened.json()["status"] == "waiting"
        assert reopened.json()["refusal_reason"] is None
        assert reopened.json()["decided_at"] is None
        assert (await act(client, admin_token, test_id, entry_id, "reopen")).status_code == 200

        assert [kind for kind, _, _ in await events(db_session, entry_id)] == [
            "entered",
            "approved",
            "refused",
            "reopened",
        ]
        entry = await entry_of(db_session, test_id, test_user.id)
        assert entry.decided_by_id is None
        refusal = [e for e in await events(db_session, entry_id) if e[0] == "refused"]
        assert refusal == [("refused", test_admin.id, "Camera off")]

    async def test_a_blank_reason_is_none_and_a_long_one_is_refused(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
    ):
        test_id, code = await open_paper(client, db_session, admin_token)
        await joined(client, user_token, code)
        entry_id = (await entry_of(db_session, test_id, test_user.id)).id

        too_long = await act(client, admin_token, test_id, entry_id, "refuse", reason="x" * 301)
        assert too_long.status_code == 422
        assert (await entry_of(db_session, test_id, test_user.id)).status == "waiting"

        blank = await act(client, admin_token, test_id, entry_id, "refuse", reason="   ")
        assert blank.status_code == 200
        assert blank.json()["refusal_reason"] is None

    async def test_bulk_approve_counts_and_skips(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token
    ):
        test_id, code = await open_paper(client, db_session, admin_token)
        other_id, other_code = await open_paper(client, db_session, admin_token)
        students = [await make_student(db_session, n) for n in range(1, 5)]
        for _, token in students[:3]:
            await joined(client, token, code)
        await joined(client, students[3][1], other_code)
        ids = [(await entry_of(db_session, test_id, user.id)).id for user, _ in students[:3]]
        foreign = (await entry_of(db_session, other_id, students[3][0].id)).id
        assert (await act(client, admin_token, test_id, ids[1], "refuse")).status_code == 200

        response = await client.post(
            f"/api/v1/tests/{test_id}/entries/approve",
            json={"entry_ids": [ids[0], ids[0], ids[1], ids[2], foreign, 999999]},
            headers=auth_headers(admin_token),
        )

        assert response.status_code == 200, response.text
        assert response.json() == {"approved": 2, "skipped": 3}
        statuses = [(await entry_of(db_session, test_id, u.id)).status for u, _ in students[:3]]
        assert statuses == ["approved", "refused", "approved"]
        assert (await entry_of(db_session, other_id, students[3][0].id)).status == "waiting"
        assert ("approved", test_admin.id, None) in await events(db_session, ids[0])

        for body in ({"entry_ids": []}, {"entry_ids": list(range(1, 202))}):
            response = await client.post(
                f"/api/v1/tests/{test_id}/entries/approve",
                json=body,
                headers=auth_headers(admin_token),
            )
            assert response.status_code == 422

    async def test_an_entry_of_another_paper_is_not_found(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
    ):
        test_id, code = await open_paper(client, db_session, admin_token)
        other_id, _ = await open_paper(client, db_session, admin_token)
        await joined(client, user_token, code)
        entry_id = (await entry_of(db_session, test_id, test_user.id)).id

        for action in ("approve", "refuse", "reopen"):
            response = await act(client, admin_token, other_id, entry_id, action)
            assert response.status_code == 404
            assert response.json()["detail"] == "Entry not found"
        response = await act(client, admin_token, other_id, entry_id, "extend", minutes=5)
        assert response.status_code == 404
        assert (await entry_of(db_session, test_id, test_user.id)).status == "waiting"

    async def test_extend(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
    ):
        test_id, code = await open_paper(client, db_session, admin_token, require_queue=False)
        await joined(client, user_token, code)
        entry_id = (await entry_of(db_session, test_id, test_user.id)).id

        for minutes in (0, 181):
            response = await act(client, admin_token, test_id, entry_id, "extend", minutes=minutes)
            assert response.status_code == 422

        before = await act(
            client, admin_token, test_id, entry_id, "extend", minutes=10, reason="Late bus"
        )
        assert before.status_code == 200, before.text
        assert before.json()["extension_minutes"] == 10
        assert (await me(client, user_token, test_id)).json()["total_minutes"] == 154

        state = await started(client, user_token, test_id)
        assert when(state["deadline_at"]) - when(state["started_at"]) == timedelta(minutes=154)

        during = await act(client, admin_token, test_id, entry_id, "extend", minutes=5)
        assert during.status_code == 200, during.text
        assert during.json()["extension_minutes"] == 15
        moved = (await me(client, user_token, test_id)).json()
        assert when(moved["deadline_at"]) - when(moved["started_at"]) == timedelta(minutes=159)
        assert [e for e in await events(db_session, entry_id) if e[0] == "extended"] == [
            ("extended", test_admin.id, "+10 min: Late bus"),
            ("extended", test_admin.id, "+5 min"),
        ]

        assert (await close(client, admin_token, test_id)).status_code == 200
        after = await act(client, admin_token, test_id, entry_id, "extend", minutes=5)
        assert after.status_code == 409
        assert after.json()["detail"] == "This entry can't be given extra time: it is handed in."
        assert (await entry_of(db_session, test_id, test_user.id)).extension_minutes == 15

    async def test_nothing_moves_on_a_closed_paper(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
    ):
        test_id, code = await open_paper(client, db_session, admin_token)
        await joined(client, user_token, code)
        entry_id = (await entry_of(db_session, test_id, test_user.id)).id
        assert (await close(client, admin_token, test_id)).status_code == 200

        approve = await act(client, admin_token, test_id, entry_id, "approve")
        assert approve.status_code == 409
        assert approve.json()["detail"] == NOT_OPEN
        bulk = await client.post(
            f"/api/v1/tests/{test_id}/entries/approve",
            json={"entry_ids": [entry_id]},
            headers=auth_headers(admin_token),
        )
        assert bulk.status_code == 409
        assert (await act(client, admin_token, test_id, entry_id, "refuse")).status_code == 409
        assert (await entry_of(db_session, test_id, test_user.id)).status == "expired"


# === 5. Start ===


class TestStart:
    async def test_start_opens_the_sitting(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
    ):
        test_id, code = await open_paper(client, db_session, admin_token, require_queue=False)
        await joined(client, user_token, code)

        state = await started(client, user_token, test_id)

        assert state["status"] == "in_progress"
        assert state["attempt_id"] is not None
        assert when(state["deadline_at"]) - when(state["started_at"]) == timedelta(
            minutes=PAPER_MINUTES
        )
        assert 0 < state["remaining_seconds"] <= PAPER_MINUTES * 60
        attempt = await fresh(db_session, TestAttempt, state["attempt_id"])
        assert attempt.status == AttemptStatus.IN_PROGRESS
        assert attempt.current_module_id is not None
        assert attempt.domain_breakdown["_config"]["mock"] is True
        entry = await entry_of(db_session, test_id, test_user.id)
        assert entry.attempt_id == attempt.id
        assert [kind for kind, _, _ in await events(db_session, entry.id)][-1] == "started"

        again = await started(client, user_token, test_id)
        assert again["attempt_id"] == state["attempt_id"]
        count = await db_session.scalar(
            select(func.count()).select_from(TestAttempt).where(TestAttempt.test_id == test_id)
        )
        assert count == 1

    async def test_only_a_let_in_entry_starts(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
    ):
        test_id, code = await open_paper(client, db_session, admin_token)

        no_entry = await start(client, user_token, test_id)
        assert no_entry.status_code == 403
        assert no_entry.json()["detail"] == JOIN_FIRST

        await joined(client, user_token, code)
        waiting = await start(client, user_token, test_id)
        assert waiting.status_code == 409
        assert waiting.json()["detail"] == "You haven't been let in yet."

        entry_id = (await entry_of(db_session, test_id, test_user.id)).id
        assert (await act(client, admin_token, test_id, entry_id, "refuse")).status_code == 200
        refused = await start(client, user_token, test_id)
        assert refused.status_code == 409
        assert refused.json()["detail"] == "Your entry was refused."
        assert await db_session.scalar(select(func.count()).select_from(TestAttempt)) == 0

    async def test_post_attempts_goes_through_the_entry(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
    ):
        test_id, code = await open_paper(client, db_session, admin_token)

        async def post_attempt():
            return await client.post(
                "/api/v1/attempts",
                json={"test_id": test_id, "access_code": code},
                headers=auth_headers(user_token),
            )

        no_entry = await post_attempt()
        assert no_entry.status_code == 403
        assert no_entry.json()["detail"] == JOIN_FIRST

        await joined(client, user_token, code)
        waiting = await post_attempt()
        assert waiting.status_code == 403
        assert await db_session.scalar(select(func.count()).select_from(TestAttempt)) == 0

        entry_id = (await entry_of(db_session, test_id, test_user.id)).id
        assert (await act(client, admin_token, test_id, entry_id, "approve")).status_code == 200
        first = await post_attempt()
        assert first.status_code == 201, first.text
        assert first.json()["current_module_id"] is not None
        entry = await entry_of(db_session, test_id, test_user.id)
        assert entry.status == "in_progress"
        assert entry.attempt_id == first.json()["id"]
        attempt = await fresh(db_session, TestAttempt, entry.attempt_id)
        assert attempt.deadline_at is not None

        second = await post_attempt()
        assert second.status_code == 201
        assert second.json()["id"] == first.json()["id"]
        assert (await started(client, user_token, test_id))["attempt_id"] == first.json()["id"]

    async def test_the_last_hand_in_hands_in_the_entry(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
    ):
        test_id, code = await open_paper(client, db_session, admin_token, require_queue=False)
        await joined(client, user_token, code)
        await started(client, user_token, test_id)

        for _ in range(4):
            if (await hand_in_paper(client, user_token, test_id))["phase"] == "finished":
                break
        else:
            pytest.fail("the sitting didn't finish after four modules")

        entry = await entry_of(db_session, test_id, test_user.id)
        assert entry.status == "submitted"
        assert ("submitted", test_user.id, None) in await events(db_session, entry.id)
        state = (await me(client, user_token, test_id)).json()
        assert state["status"] == "submitted"
        assert state["meeting_url"] is None
        assert state["remaining_seconds"] is None
        again = await start(client, user_token, test_id)
        assert again.status_code == 409
        assert again.json()["detail"] == "You've already handed in."


# === 6. Close ===


class TestClose:
    async def test_close_hands_in_the_writers_and_expires_the_rest(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token
    ):
        test_id, code = await open_paper(client, db_session, admin_token)
        (writer, writer_token), (waiter, waiter_token), (idle, idle_token) = [
            await make_student(db_session, n) for n in range(1, 4)
        ]
        for token in (writer_token, waiter_token, idle_token):
            await joined(client, token, code)
        for user in (writer, idle):
            entry_id = (await entry_of(db_session, test_id, user.id)).id
            assert (await act(client, admin_token, test_id, entry_id, "approve")).status_code == 200
        attempt_id = (await started(client, writer_token, test_id))["attempt_id"]
        # Reading and Writing handed in and the break cut short; Math Module 1 under way
        for _ in range(2):
            done = await hand_in_paper(client, writer_token, test_id)
            assert done["phase"] != "finished"
        resumed = await client.post(
            f"/api/v1/mock/{test_id}/end-break", headers=auth_headers(writer_token)
        )
        assert resumed.json()["phase"] == "module", resumed.text

        response = await close(client, admin_token, test_id)

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["mock_status"] == "expired"
        assert body["closed_at"] is not None
        assert (body["handed_in"], body["expired"]) == (1, 2)

        attempt = await fresh(db_session, TestAttempt, attempt_id)
        assert attempt.status == AttemptStatus.COMPLETED
        assert attempt.is_auto_submitted is True
        assert attempt.current_module_id is None
        assert attempt.reading_writing_scaled_score is not None
        # Math Module 1 was open at the close: marked as it stood, with nothing answered
        # (D-f), so Math is scored on it and the total counts both sections
        assert attempt.math_scaled_score is not None
        assert attempt.total_score == (
            attempt.reading_writing_scaled_score + attempt.math_scaled_score
        )
        rows = (
            (
                await db_session.execute(
                    select(ModuleResult)
                    .where(ModuleResult.attempt_id == attempt_id)
                    .order_by(ModuleResult.id)
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 3
        assert (rows[-1].answered_count, rows[-1].is_auto_submitted) == (0, True)

        entry = await entry_of(db_session, test_id, writer.id)
        assert entry.status == "submitted"
        assert ("auto_submitted", test_admin.id, "The mock closed") in await events(
            db_session, entry.id
        )
        for user in (waiter, idle):
            entry = await entry_of(db_session, test_id, user.id)
            assert entry.status == "expired"
            assert entry.attempt_id is None
            assert ("expired", test_admin.id, None) in await events(db_session, entry.id)
        started_by = (
            (
                await db_session.execute(
                    select(TestAttempt.user_id).where(TestAttempt.test_id == test_id)
                )
            )
            .scalars()
            .all()
        )
        assert started_by == [writer.id]

        state = (await me(client, idle_token, test_id)).json()
        assert state["status"] == "expired"
        assert state["paper_status"] == "expired"
        assert state["meeting_url"] is None
        assert (await start(client, idle_token, test_id)).json()["detail"] == (
            "This sitting has closed."
        )

        again = await close(client, admin_token, test_id)
        assert again.status_code == 200
        assert (again.json()["handed_in"], again.json()["expired"]) == (0, 0)

        released = await client.post(
            f"/api/v1/tests/{test_id}/release-review", headers=auth_headers(admin_token)
        )
        assert released.status_code == 200, released.text

    async def test_close_marks_the_answers_the_server_holds(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
    ):
        test_id, code = await open_paper(client, db_session, admin_token, require_queue=False)
        await joined(client, user_token, code)
        attempt_id = (await started(client, user_token, test_id))["attempt_id"]
        attempt = await fresh(db_session, TestAttempt, attempt_id)
        module_id = attempt.current_module_id
        question_ids = (
            (await db_session.execute(select(Question.id).where(Question.module_id == module_id)))
            .scalars()
            .all()
        )
        stray = await db_session.scalar(
            select(Question.id).where(Question.module_id != module_id).limit(1)
        )
        attempt.answer_sheet = {
            str(question_ids[0]): "B",
            str(question_ids[1]): "C",
            str(stray): "B",
        }
        await db_session.commit()

        assert (await close(client, admin_token, test_id)).json()["handed_in"] == 1

        result = (
            await db_session.execute(
                select(ModuleResult).where(ModuleResult.attempt_id == attempt_id)
            )
        ).scalar_one()
        assert result.module_id == module_id
        assert result.is_auto_submitted is True
        assert (result.correct_count, result.answered_count) == (1, 2)
        answers = (
            (
                await db_session.execute(
                    select(AttemptAnswer.question_id).where(AttemptAnswer.attempt_id == attempt_id)
                )
            )
            .scalars()
            .all()
        )
        assert sorted(answers) == sorted(question_ids)
        attempt = await fresh(db_session, TestAttempt, attempt_id)
        assert attempt.answered_count == 2
        assert attempt.math_scaled_score is None

    async def test_close_with_nothing_answered_marks_the_open_module_empty(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
    ):
        test_id, code = await open_paper(client, db_session, admin_token, require_queue=False)
        await joined(client, user_token, code)
        attempt_id = (await started(client, user_token, test_id))["attempt_id"]
        first_module = (await fresh(db_session, TestAttempt, attempt_id)).current_module_id

        assert (await close(client, admin_token, test_id)).json()["handed_in"] == 1

        attempt = await fresh(db_session, TestAttempt, attempt_id)
        assert attempt.status == AttemptStatus.COMPLETED
        assert attempt.is_auto_submitted is True
        assert attempt.answered_count == 0
        # R20 "mark the current module" (D-f): a result with nothing answered, so
        # Reading and Writing has its lowest score; Math was never reached
        assert attempt.reading_writing_scaled_score is not None
        assert attempt.math_scaled_score is None
        assert attempt.total_score == attempt.reading_writing_scaled_score
        rows = (
            (
                await db_session.execute(
                    select(ModuleResult).where(ModuleResult.attempt_id == attempt_id)
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1
        assert rows[0].module_id == first_module
        assert (rows[0].answered_count, rows[0].correct_count) == (0, 0)
        assert rows[0].is_auto_submitted is True

    async def test_close_hands_in_a_sitting_without_an_entry_but_not_a_preview(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token
    ):
        test_id, code = await open_paper(client, db_session, admin_token)
        student, _ = await make_student(db_session, 1)
        first_module = await db_session.scalar(
            select(TestModule.id).where(
                TestModule.test_id == test_id,
                TestModule.section == RW,
                TestModule.module == M1,
            )
        )
        # Started before the queue existed
        loose = TestAttempt(
            user_id=student.id,
            test_id=test_id,
            current_module_id=first_module,
            started_at=datetime.now(UTC),
            domain_breakdown={"_config": {"mock": True, "scope": "full", "time_multiplier": 1.0}},
        )
        db_session.add(loose)
        await db_session.commit()
        loose_id = loose.id
        preview = await client.post(
            "/api/v1/attempts", json={"test_id": test_id}, headers=auth_headers(admin_token)
        )
        assert preview.status_code == 201, preview.text

        blocked = await client.post(
            f"/api/v1/tests/{test_id}/release-review", headers=auth_headers(admin_token)
        )
        assert blocked.status_code == 409

        response = await close(client, admin_token, test_id)

        assert response.json()["handed_in"] == 1
        loose = await fresh(db_session, TestAttempt, loose_id)
        assert loose.status == AttemptStatus.COMPLETED
        assert loose.is_auto_submitted is True
        own = await fresh(db_session, TestAttempt, preview.json()["id"])
        assert own.status == AttemptStatus.IN_PROGRESS
        released = await client.post(
            f"/api/v1/tests/{test_id}/release-review", headers=auth_headers(admin_token)
        )
        assert released.status_code == 200, released.text

    async def test_the_queue_shows_the_close(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
    ):
        test_id, code = await open_paper(client, db_session, admin_token, require_queue=False)
        await joined(client, user_token, code)
        await started(client, user_token, test_id)
        await hand_in_paper(client, user_token, test_id)
        assert (await close(client, admin_token, test_id)).status_code == 200

        body = (await get_queue(client, admin_token, test_id)).json()

        row = body["rows"][0]
        assert row["status"] == "submitted"
        assert row["is_auto_submitted"] is True
        assert row["answered"] == 2
        assert row["submitted_at"] is not None
        assert row["remaining_seconds"] is None
        assert body["paper"]["mock_status"] == "expired"
        assert body["counts"]["submitted"] == 1


# === 7. Settle ===


class TestSettle:
    async def test_a_waiting_entry_of_a_closed_paper_reads_as_expired(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
    ):
        test_id, code = await open_paper(client, db_session, admin_token)
        await joined(client, user_token, code)
        # Closed without the close running, as a paper closed before Phase 5 was
        test = await fresh(db_session, Test, test_id)
        test.mock_status = "expired"
        await db_session.commit()

        state = (await me(client, user_token, test_id)).json()

        assert state["status"] == "expired"
        assert state["people_ahead"] is None
        entry = await entry_of(db_session, test_id, test_user.id)
        assert entry.status == "expired"
        assert ("expired", None, None) in await events(db_session, entry.id)

    async def test_the_queue_settles_its_rows(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
    ):
        test_id, code = await open_paper(client, db_session, admin_token)
        await joined(client, user_token, code)
        test = await fresh(db_session, Test, test_id)
        test.mock_status = "expired"
        await db_session.commit()

        body = (await get_queue(client, admin_token, test_id)).json()

        assert body["counts"]["waiting"] == 0
        assert body["counts"]["expired"] == 1
        assert body["rows"][0]["status"] == "expired"


# === 8. Permissions and the queue ===


class TestPermissions:
    async def test_only_the_owner_teacher_runs_the_queue(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_teacher,
        teacher_token,
        test_user,
        user_token,
    ):
        test_id, code = await open_paper(client, db_session, admin_token)
        await joined(client, user_token, code)
        entry_id = (await entry_of(db_session, test_id, test_user.id)).id

        assert (await get_queue(client, teacher_token, test_id)).status_code == 404
        for action in ("approve", "refuse", "reopen"):
            response = await act(client, teacher_token, test_id, entry_id, action)
            assert response.status_code == 404, action
            assert response.json()["detail"] == "Test not found"
        extend = await act(client, teacher_token, test_id, entry_id, "extend", minutes=5)
        assert extend.status_code == 404
        bulk = await client.post(
            f"/api/v1/tests/{test_id}/entries/approve",
            json={"entry_ids": [entry_id]},
            headers=auth_headers(teacher_token),
        )
        assert bulk.status_code == 404
        assert (await entry_of(db_session, test_id, test_user.id)).status == "waiting"

        test = await fresh(db_session, Test, test_id)
        test.owner_id = test_teacher.id
        await db_session.commit()
        assert (await get_queue(client, teacher_token, test_id)).status_code == 200
        extend = await act(client, teacher_token, test_id, entry_id, "extend", minutes=5)
        assert extend.status_code == 200, extend.text
        assert extend.json()["extension_minutes"] == 5
        # Launch and close stay with admins
        assert (await launch(client, teacher_token, test_id)).status_code == 403
        assert (await close(client, teacher_token, test_id)).status_code == 403

    async def test_students_are_kept_off_the_staff_routes(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
    ):
        test_id, code = await open_paper(client, db_session, admin_token)
        await joined(client, user_token, code)
        entry_id = (await entry_of(db_session, test_id, test_user.id)).id

        assert (await get_queue(client, user_token, test_id)).status_code == 403
        for action in ("approve", "refuse", "reopen"):
            assert (await act(client, user_token, test_id, entry_id, action)).status_code == 403
        response = await act(client, user_token, test_id, entry_id, "extend", minutes=5)
        assert response.status_code == 403
        assert (await launch(client, user_token, test_id)).status_code == 403
        assert (await close(client, user_token, test_id)).status_code == 403
        assert (await entry_of(db_session, test_id, test_user.id)).status == "waiting"

    async def test_no_student_route_takes_an_entry_id(self):
        # The schema lists every route, however the routers are included
        paths = {
            path: operations
            for path, operations in app.openapi()["paths"].items()
            if path.startswith("/api/v1/mock/")
        }
        # The lobby's join, me, start and fullscreen-exit; the paper's paper, answers,
        # submit and end-break
        assert len(paths) == 8
        for path, operations in paths.items():
            assert "entry" not in path, path
            params = {
                param["name"]
                for operation in operations.values()
                if isinstance(operation, dict)
                for param in operation.get("parameters", [])
                if param.get("in") == "path"
            }
            assert params <= {"test_id"}, path

    async def test_the_queue_holds_no_email_or_phone(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
    ):
        test_id, code = await open_paper(client, db_session, admin_token)
        await joined(client, user_token, code)
        nameless, nameless_token = await make_student(db_session, 7)
        nameless.full_name = "  "
        await db_session.commit()
        await joined(client, nameless_token, code)

        response = await get_queue(client, admin_token, test_id)

        assert response.status_code == 200, response.text
        text = response.text
        for secret in ("student@test.com", "+998901234567", "sitter7@test.com", "+998900000007"):
            assert secret not in text
        rows = response.json()["rows"]
        assert [row["name"] for row in rows] == ["Test Student", "sitter7"]
        for row in rows:
            assert not {"email", "phone", "score", "total_score"} & set(row)

    async def test_queue_tabs_search_and_counts(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token
    ):
        test_id, code = await open_paper(client, db_session, admin_token)
        students = [await make_student(db_session, n) for n in range(1, 4)]
        for _, token in students:
            await joined(client, token, code)
        first = await entry_of(db_session, test_id, students[0][0].id)
        assert (await act(client, admin_token, test_id, first.id, "approve")).status_code == 200

        waiting = (await get_queue(client, admin_token, test_id, tab="waiting")).json()
        assert [row["name"] for row in waiting["rows"]] == ["Sitter 2", "Sitter 3"]
        assert waiting["counts"] == {
            "waiting": 2,
            "approved": 1,
            "in_progress": 0,
            "submitted": 0,
            "refused": 0,
            "expired": 0,
            "all": 3,
        }
        assert waiting["truncated"] is False

        by_name = (
            await get_queue(client, admin_token, test_id, tab="waiting", q="sitter 1")
        ).json()
        assert [row["name"] for row in by_name["rows"]] == ["Sitter 1"]
        by_id = (await get_queue(client, admin_token, test_id, q=first.display_id.lower())).json()
        assert [row["entry_id"] for row in by_id["rows"]] == [first.id]
        wildcard = (await get_queue(client, admin_token, test_id, q="%")).json()
        assert wildcard["rows"] == []
        assert (await get_queue(client, admin_token, test_id, tab="bogus")).status_code == 422


# === 9. Full screen ===


class TestFullscreenExit:
    async def test_counted_only_while_writing(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
    ):
        test_id, code = await open_paper(client, db_session, admin_token, require_queue=False)
        url = f"/api/v1/mock/{test_id}/fullscreen-exit"

        assert (await client.post(url, headers=auth_headers(user_token))).status_code == 204
        await joined(client, user_token, code)
        assert (await client.post(url, headers=auth_headers(user_token))).status_code == 204
        entry = await entry_of(db_session, test_id, test_user.id)
        assert entry.fullscreen_exits == 0

        await started(client, user_token, test_id)
        for _ in range(2):
            assert (await client.post(url, headers=auth_headers(user_token))).status_code == 204
        entry = await entry_of(db_session, test_id, test_user.id)
        assert entry.fullscreen_exits == 2
        kinds = [kind for kind, _, _ in await events(db_session, entry.id)]
        assert kinds.count("fullscreen_exit") == 2

        assert (await close(client, admin_token, test_id)).status_code == 200
        assert (await client.post(url, headers=auth_headers(user_token))).status_code == 204
        entry = await entry_of(db_session, test_id, test_user.id)
        assert entry.fullscreen_exits == 2
        queue = (await get_queue(client, admin_token, test_id)).json()
        assert queue["rows"][0]["fullscreen_exits"] == 2


# === 10. Switches and delete ===


class TestSwitchesAndDelete:
    async def test_the_switches_are_fixed_at_launch(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token
    ):
        test_id = await build_paper(db_session)

        async def update(**body):
            return await client.patch(
                f"/api/v1/tests/{test_id}", json=body, headers=auth_headers(admin_token)
            )

        assert (await update(require_queue=False)).status_code == 200
        assert (await update(require_queue=True)).status_code == 200
        assert (await launch(client, admin_token, test_id)).status_code == 200

        for body in ({"require_queue": False}, {"require_call": True}):
            response = await update(**body)
            assert response.status_code == 409
            assert response.json()["detail"] == SWITCHES_FIXED
        test = await fresh(db_session, Test, test_id)
        assert (test.require_queue, test.require_call) == (True, False)
        # Sending the value it already has is not a change
        same = await update(require_queue=True, title="Renamed")
        assert same.status_code == 200, same.text

    async def test_a_mock_someone_entered_cant_be_deleted(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
    ):
        test_id, code = await open_paper(client, db_session, admin_token)
        await joined(client, user_token, code)
        assert (await close(client, admin_token, test_id)).status_code == 200

        response = await client.delete(
            f"/api/v1/tests/{test_id}", headers=auth_headers(admin_token)
        )

        assert response.status_code == 409
        assert response.json()["detail"] == "Students have entered this mock. Close it instead."
        assert await fresh(db_session, Test, test_id) is not None


# === 11. Mock mode and publishing after launch ===


class TestLaunchedPaperStaysPut:
    async def test_a_launched_mock_stays_a_mock(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
    ):
        """Off and on again would list the paper as practice and skip the launch checks."""
        test_id, _ = await open_paper(client, db_session, admin_token)
        closed_id, _ = await open_paper(client, db_session, admin_token)
        assert (await close(client, admin_token, closed_id)).status_code == 200

        for paper_id in (test_id, closed_id):
            response = await client.patch(
                f"/api/v1/tests/{paper_id}",
                json={"is_mock": False},
                headers=auth_headers(admin_token),
            )
            assert response.status_code == 409, response.text
            assert response.json()["detail"] == MOCK_FOR_GOOD
            assert (await fresh(db_session, Test, paper_id)).is_mock is True

        # Still a mock, so the open paper keeps its module guards
        first_module = await db_session.scalar(
            select(TestModule.id).where(
                TestModule.test_id == test_id, TestModule.section == RW, TestModule.module == M1
            )
        )
        refused = await client.delete(
            f"/api/v1/tests/modules/{first_module}", headers=auth_headers(admin_token)
        )
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"].startswith("This paper is open")
        catalog = await client.get("/api/v1/tests", headers=auth_headers(user_token))
        assert catalog.status_code == 200
        assert test_id not in {item["id"] for item in catalog.json()["items"]}

    async def test_a_launched_mock_stays_published(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
    ):
        test_id, code = await open_paper(client, db_session, admin_token)
        closed_id, _ = await open_paper(client, db_session, admin_token)
        assert (await close(client, admin_token, closed_id)).status_code == 200

        for paper_id in (test_id, closed_id):
            response = await client.patch(
                f"/api/v1/tests/{paper_id}",
                json={"is_published": False},
                headers=auth_headers(admin_token),
            )
            assert response.status_code == 409, response.text
            assert response.json()["detail"] == PUBLISHED_FOR_GOOD
            assert (await fresh(db_session, Test, paper_id)).is_published is True
        # Sending the value it already has is not a change
        same = await client.patch(
            f"/api/v1/tests/{test_id}",
            json={"is_published": True, "title": "Renamed"},
            headers=auth_headers(admin_token),
        )
        assert same.status_code == 200, same.text
        # The code still reaches the open paper
        assert (await joined(client, user_token, code))["test_id"] == test_id

    async def test_a_draft_mock_can_still_be_switched(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token
    ):
        test_id = await build_paper(db_session)

        for body in ({"is_published": True}, {"is_published": False}, {"is_mock": False}):
            response = await client.patch(
                f"/api/v1/tests/{test_id}", json=body, headers=auth_headers(admin_token)
            )
            assert response.status_code == 200, (body, response.text)
        assert (await fresh(db_session, Test, test_id)).is_mock is False

    async def test_a_launch_in_the_same_edit_fixes_the_same_fields(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token
    ):
        """One PATCH that launches a draft can't also make the change a launched paper refuses."""
        test_id = await build_paper(db_session)

        for body, detail in (
            ({"mock_status": "active", "is_published": False}, PUBLISHED_FOR_GOOD),
            ({"mock_status": "active", "is_mock": False}, MOCK_FOR_GOOD),
            ({"mock_status": "active", "require_queue": False}, SWITCHES_FIXED),
        ):
            response = await client.patch(
                f"/api/v1/tests/{test_id}", json=body, headers=auth_headers(admin_token)
            )
            assert response.status_code == 409, (body, response.text)
            assert response.json()["detail"] == detail
            # As get_db does on any error: the launch goes with the refused edit
            await db_session.rollback()
            test = await fresh(db_session, Test, test_id)
            assert (test.is_mock, test.mock_status, test.is_published) == (True, "draft", False)

        # Publishing along with the launch agrees with it
        launched = await client.patch(
            f"/api/v1/tests/{test_id}",
            json={"mock_status": "active", "is_published": True},
            headers=auth_headers(admin_token),
        )
        assert launched.status_code == 200, launched.text
        assert launched.json()["mock_status"] == "active"

    async def test_an_open_status_left_on_a_practice_test_starts_again_as_a_draft(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
    ):
        """A row switched off before the lock above: becoming a mock again never skips launch."""
        by_code = await build_paper(
            db_session, is_mock=False, mock_status="active", is_published=True
        )
        by_switch = await build_paper(
            db_session, questions=0, is_mock=False, mock_status="active", is_published=True
        )

        coded = await client.post(
            f"/api/v1/tests/{by_code}/generate-code", headers=auth_headers(admin_token)
        )
        assert coded.status_code == 200, coded.text
        assert coded.json()["mock_status"] == "draft"
        test = await fresh(db_session, Test, by_code)
        assert (test.is_mock, test.mock_status) == (True, "draft")
        missed = await join(client, user_token, test.mock_code)
        assert missed.status_code == 404
        assert missed.json()["detail"] == NO_OPEN_MOCK

        switched = await client.patch(
            f"/api/v1/tests/{by_switch}", json={"is_mock": True}, headers=auth_headers(admin_token)
        )
        assert switched.status_code == 200, switched.text
        assert switched.json()["mock_status"] == "draft"
        # So the empty paper meets the launch checks it would otherwise have skipped
        refused = await launch(client, admin_token, by_switch)
        assert refused.status_code == 409
        assert refused.json()["detail"].startswith("Can't launch yet: ")
        assert (await fresh(db_session, Test, by_switch)).mock_status == "draft"
