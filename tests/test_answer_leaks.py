"""
Tests that drills and course homework never reveal answers to questions the student
wasn't given: mock tests, unpublished tests, or questions outside a homework attempt.
"""

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Question, Test, TestModule
from app.models.courses import Course, CourseTopic, HomeworkAttempt
from app.models.enums import (
    ModuleDifficulty,
    QuestionDifficulty,
    QuestionDomain,
    QuestionType,
    SATModule,
    SATSection,
    TestType,
)
from tests.conftest import auth_headers


async def make_test(
    db: AsyncSession, label: str, *, is_mock: bool = False, is_published: bool = True, n: int = 5
) -> list[Question]:
    test = Test(
        title=f"{label} test",
        test_type=TestType.FULL_TEST,
        time_limit_minutes=60,
        is_published=is_published,
        is_mock=is_mock,
    )
    db.add(test)
    await db.flush()
    module = TestModule(
        test_id=test.id,
        section=SATSection.MATH,
        module=SATModule.MODULE_1,
        difficulty=ModuleDifficulty.STANDARD,
        time_limit_minutes=35,
        order_index=0,
    )
    db.add(module)
    await db.flush()
    questions = [
        Question(
            module_id=module.id,
            question_number=i,
            question_text=f"{label} question {i}",
            question_type=QuestionType.STUDENT_PRODUCED_RESPONSE,
            correct_answer=[str(i)],
            explanation=f"{label} explanation",
            difficulty=QuestionDifficulty.EASY,
            domain=QuestionDomain.ALGEBRA,
        )
        for i in range(1, n + 1)
    ]
    db.add_all(questions)
    await db.commit()
    return questions


@pytest.fixture
async def question_sets(db_session: AsyncSession) -> dict[str, list[Question]]:
    return {
        "practice": await make_test(db_session, "Practice"),
        "mock": await make_test(db_session, "Mock", is_mock=True),
        "draft": await make_test(db_session, "Draft", is_published=False),
    }


class TestDrills:
    @pytest.mark.asyncio
    async def test_drill_draws_only_published_practice_questions(
        self, client: AsyncClient, test_user, user_token, question_sets
    ):
        r = await client.post(
            "/api/v1/drills/create",
            json={"question_count": 20},
            headers=auth_headers(user_token),
        )
        assert r.status_code == 200
        practice_ids = {q.id for q in question_sets["practice"]}
        assert {q["id"] for q in r.json()["questions"]} == practice_ids

    @pytest.mark.asyncio
    async def test_submit_ignores_mock_and_draft_questions(
        self, client: AsyncClient, test_user, user_token, question_sets
    ):
        hidden = question_sets["mock"] + question_sets["draft"]
        r = await client.post(
            "/api/v1/drills/submit",
            json={"answers": [{"question_id": q.id, "answer": "1"} for q in hidden]},
            headers=auth_headers(user_token),
        )
        assert r.status_code == 200
        assert r.json()["questions"] == []
        assert "Mock explanation" not in r.text and "Draft explanation" not in r.text

    @pytest.mark.asyncio
    async def test_submit_answers_each_question_once(
        self, client: AsyncClient, test_user, user_token, question_sets
    ):
        q = question_sets["practice"][0]
        r = await client.post(
            "/api/v1/drills/submit",
            json={"answers": [{"question_id": q.id, "answer": a} for a in ("9", "1", "1")]},
            headers=auth_headers(user_token),
        )
        body = r.json()
        assert body["total_questions"] == 1
        # The first answer is the one graded
        assert body["questions"][0]["user_answer"] == "9"
        assert body["correct_count"] == 0

    @pytest.mark.asyncio
    async def test_submit_is_limited_to_50_answers(
        self, client: AsyncClient, test_user, user_token, question_sets
    ):
        r = await client.post(
            "/api/v1/drills/submit",
            json={"answers": [{"question_id": i, "answer": "1"} for i in range(1, 52)]},
            headers=auth_headers(user_token),
        )
        assert r.status_code == 422

    @pytest.mark.asyncio
    async def test_domains_count_only_drillable_questions(
        self, client: AsyncClient, test_user, user_token, question_sets
    ):
        r = await client.get("/api/v1/drills/domains", headers=auth_headers(user_token))
        assert r.status_code == 200
        assert r.json()["math"]["algebra"] == 5  # the mock's and the draft's aren't counted


class TestHomework:
    @pytest.mark.asyncio
    async def test_submit_and_review_only_cover_assigned_questions(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_user,
        user_token,
        question_sets,
    ):
        course = Course(title="Algebra")
        db_session.add(course)
        await db_session.flush()
        topic = CourseTopic(course_id=course.id, title="Linear equations")
        db_session.add(topic)
        await db_session.flush()
        given, not_given = question_sets["practice"][0], question_sets["mock"][0]
        attempt = HomeworkAttempt(
            user_id=test_user.id, topic_id=topic.id, question_ids_used=[given.id]
        )
        db_session.add(attempt)
        await db_session.commit()
        base = f"/api/v1/courses/{course.id}/topics/{topic.id}/homework/{attempt.id}"

        r = await client.post(
            f"{base}/submit",
            json={
                "answers": [
                    {"question_id": not_given.id, "answer": "1"},
                    {"question_id": given.id, "answer": "1"},
                    {"question_id": given.id, "answer": "7"},
                ]
            },
            headers=auth_headers(user_token),
        )
        assert r.status_code == 200
        assert (r.json()["score_correct"], r.json()["score_total"]) == (1, 1)

        r = await client.get(f"{base}/review", headers=auth_headers(user_token))
        assert r.status_code == 200
        assert [a["question_id"] for a in r.json()["answers"]] == [given.id]
        assert "Mock explanation" not in r.text

    @pytest.mark.asyncio
    async def test_review_hides_stray_answers_from_old_attempts(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_user,
        user_token,
        question_sets,
    ):
        from datetime import UTC, datetime

        from app.models.courses import HomeworkAnswer

        course = Course(title="Algebra")
        db_session.add(course)
        await db_session.flush()
        topic = CourseTopic(course_id=course.id, title="Linear equations")
        db_session.add(topic)
        await db_session.flush()
        given, stray = question_sets["practice"][0], question_sets["mock"][0]
        attempt = HomeworkAttempt(
            user_id=test_user.id,
            topic_id=topic.id,
            question_ids_used=[given.id],
            completed_at=datetime.now(UTC),
            score_correct=1,
            score_total=1,
        )
        db_session.add(attempt)
        await db_session.flush()
        # Saved before the fix: an answer to a question the attempt never had
        db_session.add_all(
            [
                HomeworkAnswer(attempt_id=attempt.id, question_id=given.id, user_answer="1"),
                HomeworkAnswer(attempt_id=attempt.id, question_id=stray.id, user_answer="1"),
            ]
        )
        await db_session.commit()

        r = await client.get(
            f"/api/v1/courses/{course.id}/topics/{topic.id}/homework/{attempt.id}/review",
            headers=auth_headers(user_token),
        )
        assert [a["question_id"] for a in r.json()["answers"]] == [given.id]
        stray_explanation = await db_session.scalar(
            select(Question.explanation).where(Question.id == stray.id)
        )
        assert stray_explanation not in r.text

    @pytest.mark.asyncio
    async def test_start_rejects_a_topic_from_another_course(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_user,
        user_token,
        question_sets,
    ):
        from app.models.courses import CourseEnrollment, HomeworkPool

        mine, other = Course(title="Mine"), Course(title="Not mine")
        db_session.add_all([mine, other])
        await db_session.flush()
        other_topic = CourseTopic(course_id=other.id, title="Hidden")
        db_session.add_all([other_topic, CourseEnrollment(user_id=test_user.id, course_id=mine.id)])
        await db_session.flush()
        db_session.add(
            HomeworkPool(topic_id=other_topic.id, question_id=question_sets["mock"][0].id)
        )
        await db_session.commit()

        # Enrolled in `mine`, so this used to hand out the other course's pool
        r = await client.post(
            f"/api/v1/courses/{mine.id}/topics/{other_topic.id}/homework/start",
            headers=auth_headers(user_token),
        )
        assert r.status_code == 404
        attempts = await db_session.scalars(
            select(HomeworkAttempt).where(HomeworkAttempt.user_id == test_user.id)
        )
        assert attempts.all() == []

    @pytest.mark.asyncio
    async def test_attempt_is_only_reachable_through_its_own_course(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_user,
        user_token,
        question_sets,
    ):
        course, other = Course(title="Algebra"), Course(title="Other")
        db_session.add_all([course, other])
        await db_session.flush()
        topic = CourseTopic(course_id=course.id, title="Linear equations")
        db_session.add(topic)
        await db_session.flush()
        attempt = HomeworkAttempt(
            user_id=test_user.id,
            topic_id=topic.id,
            question_ids_used=[question_sets["practice"][0].id],
        )
        db_session.add(attempt)
        await db_session.commit()

        wrong = f"/api/v1/courses/{other.id}/topics/{topic.id}/homework/{attempt.id}"
        r = await client.get(f"{wrong}/questions", headers=auth_headers(user_token))
        assert r.status_code == 404
        r = await client.post(
            f"{wrong}/submit", json={"answers": []}, headers=auth_headers(user_token)
        )
        assert r.status_code == 404

    @pytest.mark.asyncio
    async def test_questions_include_the_passage(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_user,
        user_token,
        question_sets,
    ):
        from app.models.test import Passage

        passage = Passage(title="The Tide", content="The tide came in slowly.")
        db_session.add(passage)
        await db_session.flush()
        q = question_sets["practice"][0]
        q.passage_id = passage.id
        course = Course(title="Reading")
        db_session.add(course)
        await db_session.flush()
        topic = CourseTopic(course_id=course.id, title="Tides")
        db_session.add(topic)
        await db_session.flush()
        attempt = HomeworkAttempt(user_id=test_user.id, topic_id=topic.id, question_ids_used=[q.id])
        db_session.add(attempt)
        await db_session.commit()

        r = await client.get(
            f"/api/v1/courses/{course.id}/topics/{topic.id}/homework/{attempt.id}/questions",
            headers=auth_headers(user_token),
        )
        assert r.status_code == 200
        assert r.json()[0]["passage"] == {"text": "The tide came in slowly.", "title": "The Tide"}
        assert "correct_answer" not in r.text


class TestDrillsDuringATest:
    @pytest.mark.asyncio
    async def test_submit_hides_answers_of_a_test_in_progress(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_user,
        user_token,
        question_sets,
    ):
        from app.models.enums import AttemptStatus
        from app.models.test import TestAttempt

        q = question_sets["practice"][0]
        module = await db_session.get(TestModule, q.module_id)
        attempt = TestAttempt(
            user_id=test_user.id, test_id=module.test_id, status=AttemptStatus.IN_PROGRESS
        )
        db_session.add(attempt)
        await db_session.commit()
        body = {"answers": [{"question_id": q.id, "answer": "1"}]}

        r = await client.post("/api/v1/drills/submit", json=body, headers=auth_headers(user_token))
        assert r.status_code == 200
        assert r.json()["questions"] == []

        attempt.status = AttemptStatus.COMPLETED
        await db_session.commit()
        r = await client.post("/api/v1/drills/submit", json=body, headers=auth_headers(user_token))
        assert [x["id"] for x in r.json()["questions"]] == [q.id]
