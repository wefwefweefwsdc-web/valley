"""Fixes from the review of Phase 2: where a sitting starts, keyless questions after the
hand-in, long answers, answer counters, mock questions in homework, public stats."""

from datetime import UTC, datetime

import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    AttemptAnswer,
    Course,
    CourseEnrollment,
    CourseTopic,
    HomeworkPool,
    Question,
    TestAttempt,
)
from app.models.enums import AttemptStatus, QuestionDomain
from tests.conftest import auth_headers
from tests.test_mock_marking import (
    EASY,
    HARD,
    M1,
    M2,
    MATH,
    RW,
    STD,
    hand_in,
    make_paper,
    modules_of,
    questions_of,
    start,
)


class TestWhereASittingStarts:
    async def test_module_1_comes_first_whatever_order_the_modules_were_saved_in(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token
    ):
        paper = await make_paper(
            db_session,
            [
                (RW, M2, EASY, [["A"], ["B"]]),
                (RW, M2, HARD, [["A"], ["B"]]),
                (RW, M1, STD, [["A"], ["B"]]),
            ],
        )
        easier, harder, module_1 = await modules_of(db_session, paper)

        attempt = await start(client, user_token, paper)

        assert attempt["current_module_id"] == module_1.id
        answers = [(q.id, q.correct_answer[0]) for q in await questions_of(db_session, module_1.id)]
        response = await hand_in(client, user_token, attempt["id"], module_1.id, answers)
        assert response.status_code == 200, response.text
        assert response.json()["next_module_id"] == harder.id
        assert easier.id != harder.id

    async def test_tied_positions_still_start_on_module_1(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token
    ):
        paper = await make_paper(
            db_session,
            [
                (MATH, M2, STD, [["1"]]),
                (MATH, M1, STD, [["1"]]),
                (RW, M2, STD, [["A"]]),
                (RW, M1, STD, [["A"]]),
            ],
        )
        modules = await modules_of(db_session, paper)
        for module in modules:
            module.order_index = 0
        await db_session.commit()
        rw_module_1 = next(m for m in modules if m.section == RW and m.module == M1)

        attempt = await start(client, user_token, paper)

        assert attempt["current_module_id"] == rw_module_1.id

    async def test_a_section_of_second_modules_alone_cannot_be_started(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token
    ):
        paper = await make_paper(db_session, [(RW, M2, EASY, [["A"]]), (RW, M2, HARD, [["A"]])])

        response = await client.post(
            "/api/v1/attempts", headers=auth_headers(user_token), json={"test_id": paper.id}
        )

        assert response.status_code == 400


class TestKeylessAfterTheHandIn:
    @pytest_asyncio.fixture
    async def finished(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token
    ) -> dict:
        """A one-module practice paper, handed in with every answer "A": one right, one
        wrong, one on a question with no key."""
        paper = await make_paper(db_session, [(RW, M1, STD, [["A"], ["B"], []])])
        questions = await questions_of(db_session, (await modules_of(db_session, paper))[0].id)
        for question in questions:
            question.domain = QuestionDomain.CRAFT_AND_STRUCTURE
        await db_session.commit()
        attempt = await start(client, user_token, paper)
        response = await hand_in(
            client,
            user_token,
            attempt["id"],
            attempt["current_module_id"],
            [(q.id, "A") for q in questions],
        )
        assert response.json()["test_completed"] is True
        return {"attempt_id": attempt["id"], "keyless_id": questions[2].id}

    async def test_the_review_leaves_it_out_of_every_count(
        self, client: AsyncClient, test_user, user_token, finished
    ):
        response = await client.get(
            f"/api/v1/attempts/{finished['attempt_id']}/review", headers=auth_headers(user_token)
        )

        assert response.status_code == 200, response.text
        data = response.json()
        assert data["summary"]["total_correct"] == 1
        assert data["summary"]["total_questions"] == 2
        assert data["summary"]["by_domain"]["craft_and_structure"]["total"] == 2
        keyless = next(
            q
            for module in data["modules"]
            for q in module["questions"]
            if q["id"] == finished["keyless_id"]
        )
        assert keyless["is_correct"] is None
        assert keyless["user_answer"] == "A"

    async def test_the_attempt_page_leaves_it_out_of_the_domains(
        self, client: AsyncClient, test_user, user_token, finished
    ):
        response = await client.get(
            f"/api/v1/attempts/{finished['attempt_id']}", headers=auth_headers(user_token)
        )

        assert response.status_code == 200, response.text
        data = response.json()
        [domain] = data["domain_breakdown"]
        assert (domain["correct"], domain["total"]) == (1, 2)
        [module] = data["module_results"]
        assert module["total_count"] == 2

    async def test_its_answer_row_is_not_marked(self, db_session: AsyncSession, finished):
        row = (
            await db_session.execute(
                select(AttemptAnswer).where(
                    AttemptAnswer.attempt_id == finished["attempt_id"],
                    AttemptAnswer.question_id == finished["keyless_id"],
                )
            )
        ).scalar_one()

        assert row.is_correct is None


class TestHandInWrites:
    async def test_an_overlong_answer_is_cut_to_fit_and_the_hand_in_goes_through(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token
    ):
        paper = await make_paper(db_session, [(MATH, M1, STD, [["12"]])])
        attempt = await start(client, user_token, paper)
        [question] = await questions_of(db_session, attempt["current_module_id"])

        response = await hand_in(
            client,
            user_token,
            attempt["id"],
            attempt["current_module_id"],
            [(question.id, "9" * 300)],
        )

        assert response.status_code == 200, response.text
        row = (
            await db_session.execute(
                select(AttemptAnswer).where(AttemptAnswer.attempt_id == attempt["id"])
            )
        ).scalar_one()
        assert row.answer == "9" * 255
        assert row.is_correct is False

    async def test_counters_add_one_per_answer_in_the_database(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token, test_teacher
    ):
        paper = await make_paper(db_session, [(RW, M1, STD, [["A"], ["B"], ["C"]])])
        module_id = (await modules_of(db_session, paper))[0].id
        right, wrong, blank = await questions_of(db_session, module_id)
        right.times_answered, right.times_correct = 4, 2
        await db_session.commit()

        attempt = await start(client, user_token, paper)
        response = await hand_in(
            client,
            user_token,
            attempt["id"],
            module_id,
            [(right.id, "A"), (wrong.id, "D"), (blank.id, None)],
        )

        assert response.status_code == 200, response.text
        counts = {
            q.id: (q.times_answered, q.times_correct)
            for q in (
                await db_session.execute(
                    select(Question)
                    .where(Question.module_id == module_id)
                    .execution_options(populate_existing=True)
                )
            ).scalars()
        }
        assert counts[right.id] == (5, 3)
        assert counts[wrong.id] == (1, 0)
        assert counts[blank.id] == (0, 0)


class TestMockQuestionsStayOutOfHomework:
    @pytest_asyncio.fixture
    async def pooled(self, db_session: AsyncSession, test_user) -> dict:
        """A practice paper whose two questions are in a topic's homework pool, with the
        student enrolled in the course."""
        paper = await make_paper(db_session, [(RW, M1, STD, [["A"], ["B"]])])
        questions = await questions_of(db_session, (await modules_of(db_session, paper))[0].id)
        course = Course(title="Reading")
        db_session.add(course)
        await db_session.flush()
        topic = CourseTopic(course_id=course.id, title="Main ideas")
        db_session.add(topic)
        await db_session.flush()
        for index, question in enumerate(questions):
            db_session.add(
                HomeworkPool(topic_id=topic.id, question_id=question.id, order_index=index)
            )
        db_session.add(CourseEnrollment(user_id=test_user.id, course_id=course.id))
        await db_session.commit()
        return {"paper": paper, "topic": topic, "questions": questions}

    def base(self, topic: CourseTopic) -> str:
        return f"/api/v1/courses/{topic.course_id}/topics/{topic.id}/homework"

    async def test_generating_a_code_refuses_to_turn_a_pooled_paper_into_a_mock(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token, pooled
    ):
        paper = pooled["paper"]

        response = await client.post(
            f"/api/v1/tests/{paper.id}/generate-code", headers=auth_headers(admin_token)
        )

        assert response.status_code == 409, response.text
        await db_session.refresh(paper)
        assert paper.is_mock is False
        assert paper.mock_code is None

    async def test_an_edit_refuses_it_too(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token, pooled
    ):
        paper = pooled["paper"]

        response = await client.patch(
            f"/api/v1/tests/{paper.id}", headers=auth_headers(admin_token), json={"is_mock": True}
        )

        assert response.status_code == 409, response.text
        await db_session.refresh(paper)
        assert paper.is_mock is False

    async def test_an_unpooled_paper_still_becomes_a_mock(
        self, client: AsyncClient, db_session: AsyncSession, test_admin, admin_token
    ):
        paper = await make_paper(db_session, [(RW, M1, STD, [["A"]])])

        response = await client.patch(
            f"/api/v1/tests/{paper.id}", headers=auth_headers(admin_token), json={"is_mock": True}
        )

        assert response.status_code == 200, response.text

    async def test_a_pool_whose_paper_became_a_mock_gives_no_homework(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token, pooled
    ):
        pooled["paper"].is_mock = True
        await db_session.commit()

        response = await client.post(
            f"{self.base(pooled['topic'])}/start", headers=auth_headers(user_token)
        )

        assert response.status_code == 400

    async def test_homework_started_before_the_flip_shows_and_marks_no_mock_question(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token, pooled
    ):
        base = self.base(pooled["topic"])
        started = await client.post(f"{base}/start", headers=auth_headers(user_token))
        assert started.status_code == 200, started.text
        attempt_id = started.json()["attempt_id"]
        pooled["paper"].is_mock = True
        await db_session.commit()

        shown = await client.get(f"{base}/{attempt_id}/questions", headers=auth_headers(user_token))
        submitted = await client.post(
            f"{base}/{attempt_id}/submit",
            headers=auth_headers(user_token),
            json={"answers": [{"question_id": q.id, "answer": "A"} for q in pooled["questions"]]},
        )

        assert shown.status_code == 200, shown.text
        assert shown.json() == []
        assert submitted.status_code == 200, submitted.text
        assert submitted.json()["score_total"] == 0

    async def test_homework_handed_in_before_the_flip_no_longer_reveals_the_keys(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token, pooled
    ):
        base = self.base(pooled["topic"])
        started = await client.post(f"{base}/start", headers=auth_headers(user_token))
        attempt_id = started.json()["attempt_id"]
        submitted = await client.post(
            f"{base}/{attempt_id}/submit",
            headers=auth_headers(user_token),
            json={"answers": [{"question_id": q.id, "answer": "A"} for q in pooled["questions"]]},
        )
        assert submitted.json()["score_total"] == 2
        before = await client.get(f"{base}/{attempt_id}/review", headers=auth_headers(user_token))
        assert len(before.json()["answers"]) == 2
        pooled["paper"].is_mock = True
        await db_session.commit()

        after = await client.get(f"{base}/{attempt_id}/review", headers=auth_headers(user_token))

        assert after.status_code == 200, after.text
        assert after.json()["answers"] == []


class TestPublicStats:
    async def test_no_score_average_and_no_mock_sittings(
        self, client: AsyncClient, db_session: AsyncSession, test_user
    ):
        practice = await make_paper(db_session, [(RW, M1, STD, [["A"]])])
        mock = await make_paper(db_session, [(RW, M1, STD, [["A"]])], mock=True)
        now = datetime.now(UTC)
        for test in (practice, mock):
            db_session.add(
                TestAttempt(
                    user_id=test_user.id,
                    test_id=test.id,
                    status=AttemptStatus.COMPLETED,
                    started_at=now,
                    completed_at=now,
                    total_score=1200,
                )
            )
        await db_session.commit()

        response = await client.get("/api/v1/analytics/public/stats")

        assert response.status_code == 200
        data = response.json()
        assert "avg_score" not in data
        assert data["tests_completed"] == 1
