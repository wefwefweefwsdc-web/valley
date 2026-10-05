"""Hand-ins through the API: marking, routing and scores (mock-test-prompt.md R23-R25, H8)."""

import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AttemptAnswer, ModuleResult, Question, Test, TestAttempt, TestModule
from app.models.enums import (
    ModuleDifficulty,
    QuestionType,
    SATModule,
    SATSection,
    TestType,
)
from tests.conftest import auth_headers

RW, MATH = SATSection.READING_WRITING, SATSection.MATH
M1, M2 = SATModule.MODULE_1, SATModule.MODULE_2
STD, EASY, HARD = ModuleDifficulty.STANDARD, ModuleDifficulty.EASIER, ModuleDifficulty.HARDER
CODE = "MARK23"


async def make_paper(
    session: AsyncSession,
    modules: list[tuple[SATSection, SATModule, ModuleDifficulty, list[list[str]]]],
    *,
    mock: bool = False,
) -> Test:
    """A published paper; each module is given as the answer keys of its questions."""
    test = Test(
        title="Marking paper",
        test_type=TestType.FULL_TEST,
        is_published=True,
        is_mock=mock,
        mock_code=CODE if mock else None,
        mock_status="active" if mock else "draft",
    )
    session.add(test)
    await session.flush()
    for index, (section, module, difficulty, keys) in enumerate(modules):
        row = TestModule(
            test_id=test.id,
            section=section,
            module=module,
            difficulty=difficulty,
            time_limit_minutes=32,
            order_index=index,
        )
        session.add(row)
        await session.flush()
        for number, key in enumerate(keys, start=1):
            session.add(
                Question(
                    module_id=row.id,
                    question_number=number,
                    question_text=f"Question {number}",
                    question_type=QuestionType.STUDENT_PRODUCED_RESPONSE,
                    options=None,
                    correct_answer=key,
                )
            )
    await session.commit()
    return test


async def start(client: AsyncClient, token: str, test: Test) -> dict:
    body: dict = {"test_id": test.id}
    if test.is_mock:
        # A mock with no queue lets the student in on joining
        joined = await client.post(
            "/api/v1/mock/join", headers=auth_headers(token), json={"code": CODE}
        )
        assert joined.status_code == 200, joined.text
        body["access_code"] = CODE
    response = await client.post("/api/v1/attempts", headers=auth_headers(token), json=body)
    assert response.status_code == 201, response.text
    return response.json()


async def modules_of(session: AsyncSession, test: Test) -> list[TestModule]:
    result = await session.execute(
        select(TestModule).where(TestModule.test_id == test.id).order_by(TestModule.order_index)
    )
    return list(result.scalars().all())


async def questions_of(session: AsyncSession, module_id: int) -> list[Question]:
    result = await session.execute(
        select(Question).where(Question.module_id == module_id).order_by(Question.question_number)
    )
    return list(result.scalars().all())


async def hand_in(
    client: AsyncClient,
    token: str,
    attempt_id: int,
    module_id: int,
    answers: list[tuple[int, str | None]],
    seconds: int = 300,
):
    return await client.post(
        f"/api/v1/attempts/{attempt_id}/submit-module",
        headers=auth_headers(token),
        json={
            "module_id": module_id,
            "answers": [
                {"question_id": qid, "answer": answer, "time_spent_seconds": 10}
                for qid, answer in answers
            ],
            "time_spent_seconds": seconds,
        },
    )


async def hand_in_on_paper(
    client: AsyncClient, token: str, test: Test, answers: dict[str, str]
) -> dict:
    """A student's mock hand-in: save the open module's answers by position, then hand
    it in. Returns the paper as it stands after."""
    base = f"/api/v1/mock/{test.id}"
    paper = await client.get(f"{base}/paper", headers=auth_headers(token))
    assert paper.status_code == 200, paper.text
    step = paper.json()["step"]
    saved = await client.put(
        f"{base}/answers", headers=auth_headers(token), json={"step": step, "answers": answers}
    )
    assert saved.status_code == 200, saved.text
    response = await client.post(
        f"{base}/submit", headers=auth_headers(token), params={"step": step}
    )
    assert response.status_code == 200, response.text
    return response.json()


async def count(session: AsyncSession, model, **where) -> int:
    query = select(func.count()).select_from(model)
    for column, value in where.items():
        query = query.where(getattr(model, column) == value)
    return (await session.execute(query)).scalar() or 0


@pytest_asyncio.fixture
async def two_modules(db_session: AsyncSession) -> Test:
    """RW Module 1 and one standard Module 2, four questions each."""
    return await make_paper(
        db_session,
        [
            (RW, M1, STD, [["A"], ["B"], ["C"], ["D"]]),
            (RW, M2, STD, [["A"], ["B"], ["C"], ["D"]]),
        ],
    )


class TestRepeatedHandIn:
    async def test_the_second_hand_in_answers_with_the_state_and_marks_nothing(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token, two_modules
    ):
        attempt = await start(client, user_token, two_modules)
        module_id = attempt["current_module_id"]
        answers = [(q.id, "A") for q in await questions_of(db_session, module_id)]

        first = await hand_in(client, user_token, attempt["id"], module_id, answers)
        second = await hand_in(client, user_token, attempt["id"], module_id, answers)

        assert first.status_code == second.status_code == 200, second.text
        assert second.json()["next_module_id"] == first.json()["next_module_id"]
        assert second.json()["module_score"] == first.json()["module_score"]
        assert await count(db_session, ModuleResult, attempt_id=attempt["id"]) == 1
        assert await count(db_session, AttemptAnswer, attempt_id=attempt["id"]) == 4
        question = (await questions_of(db_session, module_id))[0]
        await db_session.refresh(question)
        assert question.times_answered == 1

    async def test_a_repeat_after_the_last_module_is_not_an_error(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token, two_modules
    ):
        attempt = await start(client, user_token, two_modules)
        first_id = attempt["current_module_id"]
        first = await hand_in(client, user_token, attempt["id"], first_id, [])
        last_id = first.json()["next_module_id"]
        done = await hand_in(client, user_token, attempt["id"], last_id, [])
        again = await hand_in(client, user_token, attempt["id"], last_id, [])

        assert done.json()["test_completed"] is True
        assert again.status_code == 200
        assert again.json()["test_completed"] is True
        assert await count(db_session, ModuleResult, attempt_id=attempt["id"]) == 2

    async def test_a_module_that_is_not_open_is_refused(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token, two_modules
    ):
        attempt = await start(client, user_token, two_modules)
        module_2 = next(m for m in await modules_of(db_session, two_modules) if m.module == M2)

        response = await hand_in(client, user_token, attempt["id"], module_2.id, [])

        assert response.status_code == 400
        assert await count(db_session, ModuleResult, attempt_id=attempt["id"]) == 0


class TestMarking:
    async def test_a_repeated_answer_counts_once_and_the_last_one_wins(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token, two_modules
    ):
        attempt = await start(client, user_token, two_modules)
        module_id = attempt["current_module_id"]
        first = (await questions_of(db_session, module_id))[0]  # key A

        response = await hand_in(
            client,
            user_token,
            attempt["id"],
            module_id,
            [(first.id, "A"), (first.id, "A"), (first.id, "C"), (first.id, "A")],
        )

        assert response.json()["module_score"] == {"correct": 1, "total": 4}
        assert await count(db_session, AttemptAnswer, attempt_id=attempt["id"]) == 1

    async def test_a_keyless_question_is_left_out_of_the_score(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token
    ):
        paper = await make_paper(db_session, [(RW, M1, STD, [["A"], ["B"], ["C"], []])])
        attempt = await start(client, user_token, paper)
        module_id = attempt["current_module_id"]
        answers = [(q.id, "A") for q in await questions_of(db_session, module_id)]

        response = await hand_in(client, user_token, attempt["id"], module_id, answers)

        assert response.json()["module_score"] == {"correct": 1, "total": 3}
        row = (
            await db_session.execute(
                select(ModuleResult).where(ModuleResult.attempt_id == attempt["id"])
            )
        ).scalar_one()
        assert (row.total_count, row.scorable_count, row.answered_count) == (4, 3, 3)
        keyless = next(r for r in response.json()["question_results"] if r["correct_answer"] == [])
        assert keyless["is_correct"] is None

    async def test_grid_in_answers_are_compared_after_normalising(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token
    ):
        paper = await make_paper(
            db_session, [(MATH, M1, STD, [["0.5"], ["0.5"], ["0.5"], ["-4"], ["1/2", ".5"]])]
        )
        attempt = await start(client, user_token, paper)
        module_id = attempt["current_module_id"]
        ids = [q.id for q in await questions_of(db_session, module_id)]

        response = await hand_in(
            client,
            user_token,
            attempt["id"],
            module_id,
            list(zip(ids, ["0.50", " .5 ", "1/2", "-4.0", "1/2"], strict=True)),
        )

        verdicts = [r["is_correct"] for r in response.json()["question_results"]]
        # "1/2" is not "0.5": there is no numeric equivalence unless the key lists it
        assert verdicts == [True, True, False, True, True]

    async def test_completion_records_counts_and_time(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token, two_modules
    ):
        attempt = await start(client, user_token, two_modules)
        first_id = attempt["current_module_id"]
        first_qs = await questions_of(db_session, first_id)
        first = await hand_in(
            client,
            user_token,
            attempt["id"],
            first_id,
            [(first_qs[0].id, "A"), (first_qs[1].id, "  "), (first_qs[2].id, "X")],
            seconds=250,
        )
        second_id = first.json()["next_module_id"]
        second_qs = await questions_of(db_session, second_id)
        await hand_in(
            client,
            user_token,
            attempt["id"],
            second_id,
            [(q.id, key) for q, key in zip(second_qs, "ABCD", strict=True)],
            seconds=400,
        )

        row = await db_session.get(TestAttempt, attempt["id"])
        await db_session.refresh(row)
        assert row.answered_count == 2 + 4  # the blank answer is not an answer
        assert row.correct_count == 1 + 4
        assert row.time_taken_seconds == 650
        assert row.reading_writing_raw_score == 5


class TestRoutingThroughTheApi:
    async def test_a_section_without_module_2_moves_on_to_math(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token
    ):
        paper = await make_paper(
            db_session, [(RW, M1, STD, [["A"]] * 2), (MATH, M1, STD, [["1"]] * 2)]
        )
        attempt = await start(client, user_token, paper)
        math_1 = next(m for m in await modules_of(db_session, paper) if m.section == MATH)

        response = await hand_in(
            client, user_token, attempt["id"], attempt["current_module_id"], []
        )

        assert response.json()["next_module_id"] == math_1.id
        assert response.json()["test_completed"] is False

    async def test_a_two_band_section_routes_harder_at_55_percent(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token
    ):
        paper = await make_paper(
            db_session,
            [(RW, M1, STD, [["A"]] * 20), (RW, M2, EASY, [["A"]]), (RW, M2, HARD, [["A"]])],
        )
        harder = next(m for m in await modules_of(db_session, paper) if m.difficulty == HARD)
        attempt = await start(client, user_token, paper)
        module_id = attempt["current_module_id"]
        qs = await questions_of(db_session, module_id)

        response = await hand_in(
            client,
            user_token,
            attempt["id"],
            module_id,
            [(q.id, "A" if i < 11 else "B") for i, q in enumerate(qs)],
        )

        assert response.json()["next_module_id"] == harder.id


class TestScores:
    async def test_a_mock_scores_on_the_default_bands_and_tells_the_student_nothing(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token
    ):
        paper = await make_paper(
            db_session,
            [(RW, M1, STD, [["A"]] * 4), (RW, M2, STD, [["A"]] * 4)],
            mock=True,
        )
        attempt = await start(client, user_token, paper)
        # A student hands a mock in on the exam page, which speaks in positions
        first = await hand_in_on_paper(client, user_token, paper, dict.fromkeys("1234", "A"))
        assert "module_score" not in first
        assert "question_results" not in first
        assert first["total_score"] is None
        assert first["module"]["first_position"] == 5
        await hand_in_on_paper(client, user_token, paper, dict.fromkeys("5678", "A"))

        row = await db_session.get(TestAttempt, attempt["id"])
        await db_session.refresh(row)
        # A lone standard Module 2 scores on 300-700 (R25), not the full 200-800
        assert row.reading_writing_scaled_score == 700
        assert row.math_scaled_score is None
        assert row.total_score == 700

    async def test_a_practice_paper_keeps_the_full_band(
        self, client: AsyncClient, db_session: AsyncSession, test_user, user_token, two_modules
    ):
        attempt = await start(client, user_token, two_modules)
        module_id = attempt["current_module_id"]
        for _ in range(2):
            answers = [
                (q.id, key)
                for q, key in zip(await questions_of(db_session, module_id), "ABCD", strict=True)
            ]
            response = await hand_in(client, user_token, attempt["id"], module_id, answers)
            module_id = response.json()["next_module_id"]

        assert response.json()["test_completed"] is True
        row = await db_session.get(TestAttempt, attempt["id"])
        await db_session.refresh(row)
        assert row.reading_writing_scaled_score == 800
        assert row.total_score == 800
