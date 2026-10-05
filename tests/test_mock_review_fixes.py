"""Fixes from the review of Phases 0 and 1: what a student can learn about a mock, and
the lifecycle steps an admin can repeat or race."""

import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Course, CourseTopic, Question, Test, TestModule
from app.models.enums import ModuleDifficulty, SATModule, SATSection
from tests.conftest import auth_headers
from tests.test_mock_marking import CODE, make_paper, start

RW = SATSection.READING_WRITING
M1, M2 = SATModule.MODULE_1, SATModule.MODULE_2
STD = ModuleDifficulty.STANDARD


@pytest_asyncio.fixture
async def paper(db_session: AsyncSession) -> Test:
    """An open mock with two short modules."""
    return await make_paper(
        db_session, [(RW, M1, STD, [["A"], ["B"]]), (RW, M2, STD, [["A"], ["B"]])], mock=True
    )


async def set_mock(session: AsyncSession, test: Test, **values) -> None:
    for name, value in values.items():
        setattr(test, name, value)
    await session.commit()


async def get_test(client: AsyncClient, token: str, test_id: int):
    return await client.get(f"/api/v1/tests/{test_id}", headers=auth_headers(token))


class TestStudentViewOfAMock:
    async def test_a_published_draft_is_not_found(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token, paper
    ):
        await set_mock(db_session, paper, mock_status="draft")

        assert (await get_test(client, user_token, paper.id)).status_code == 404

    async def test_a_closed_mock_is_not_found_by_someone_who_never_sat_it(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token, paper
    ):
        await set_mock(db_session, paper, mock_status="expired")

        assert (await get_test(client, user_token, paper.id)).status_code == 404

    async def test_a_closed_mock_stays_visible_to_its_takers(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token, paper
    ):
        await start(client, user_token, paper)
        await set_mock(db_session, paper, mock_status="expired")

        assert (await get_test(client, user_token, paper.id)).status_code == 200

    async def test_an_open_mock_shows_no_code_and_no_lifecycle(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token, paper
    ):
        await set_mock(db_session, paper, review_on_submit=False)

        response = await get_test(client, user_token, paper.id)

        assert response.status_code == 200
        data = response.json()
        assert data["mock_code"] is None
        assert data["mock_status"] is None
        assert data["launched_at"] is None
        assert data["closed_at"] is None
        assert data["review_on_submit"] is None
        assert data["review_released"] is False
        assert CODE not in response.text

    async def test_staff_still_see_the_lifecycle(
        self, client: AsyncClient, test_admin, admin_token, paper
    ):
        data = (await get_test(client, admin_token, paper.id)).json()

        assert data["mock_status"] == "active"
        assert data["mock_code"] == CODE


class TestCreate:
    async def test_a_new_test_ignores_a_code_and_status_in_the_body(
        self, client: AsyncClient, test_admin, admin_token
    ):
        response = await client.post(
            "/api/v1/tests",
            headers=auth_headers(admin_token),
            json={
                "title": "Sneaky",
                "test_type": "full_test",
                "is_mock": True,
                "mock_code": "HACKED99",
                "mock_status": "active",
            },
        )

        assert response.status_code == 201, response.text
        assert response.json()["mock_code"] is None
        assert response.json()["mock_status"] == "draft"


class TestRegenerateCode:
    async def generate(self, client: AsyncClient, token: str, test_id: int):
        return await client.post(
            f"/api/v1/tests/{test_id}/generate-code", headers=auth_headers(token)
        )

    async def test_a_closed_mock_gets_a_new_code_and_stays_closed(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token, paper
    ):
        await set_mock(db_session, paper, mock_status="expired")

        response = await self.generate(client, admin_token, paper.id)

        assert response.status_code == 200, response.text
        assert response.json()["mock_status"] == "expired"
        assert response.json()["mock_code"] not in (None, CODE)

    async def test_a_released_mock_keeps_its_code(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token, paper
    ):
        await set_mock(db_session, paper, mock_status="expired", review_released=True)

        response = await self.generate(client, admin_token, paper.id)

        assert response.status_code == 409
        await db_session.refresh(paper)
        assert paper.mock_code == CODE

    async def test_a_draft_stays_a_draft_with_its_first_code(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token, paper
    ):
        await set_mock(db_session, paper, mock_status="draft", mock_code=None)

        response = await self.generate(client, admin_token, paper.id)

        # Launch is its own step, with its own checks
        assert response.status_code == 200
        assert response.json()["mock_status"] == "draft"
        assert response.json()["launched_at"] is None
        assert response.json()["mock_code"]


class TestRelease:
    async def test_releasing_twice_is_harmless(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token, paper
    ):
        await set_mock(db_session, paper, mock_status="expired")
        url = f"/api/v1/tests/{paper.id}/release-review"

        first = await client.post(url, headers=auth_headers(admin_token))
        second = await client.post(url, headers=auth_headers(admin_token))

        assert first.status_code == second.status_code == 200, second.text
        assert second.json()["review_released"] is True


class TestHomeworkPool:
    @pytest_asyncio.fixture
    async def topic(self, db_session: AsyncSession) -> CourseTopic:
        course = Course(title="Algebra")
        db_session.add(course)
        await db_session.flush()
        topic = CourseTopic(course_id=course.id, title="Linear equations")
        db_session.add(topic)
        await db_session.commit()
        return topic

    async def first_question(self, session: AsyncSession, test: Test) -> Question:
        result = await session.execute(
            select(Question)
            .join(TestModule, Question.module_id == TestModule.id)
            .where(TestModule.test_id == test.id)
            .order_by(Question.id)
            .limit(1)
        )
        return result.scalar_one()

    async def add(self, client: AsyncClient, token: str, topic: CourseTopic, question_id: int):
        return await client.post(
            f"/api/v1/courses/{topic.course_id}/topics/{topic.id}/pool",
            headers=auth_headers(token),
            json={"question_id": question_id},
        )

    async def test_a_mock_question_cannot_become_homework(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token, paper, topic
    ):
        question = await self.first_question(db_session, paper)

        response = await self.add(client, admin_token, topic, question.id)

        assert response.status_code == 422

    async def test_a_practice_question_can(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token, topic
    ):
        practice = await make_paper(db_session, [(RW, M1, STD, [["A"]])])
        question = await self.first_question(db_session, practice)

        response = await self.add(client, admin_token, topic, question.id)

        assert response.status_code == 201, response.text

    async def test_an_unknown_question_is_not_found(
        self, client: AsyncClient, test_admin, admin_token, topic
    ):
        assert (await self.add(client, admin_token, topic, 999_999)).status_code == 404
