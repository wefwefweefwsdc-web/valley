"""Phase 3 of the mock brief: create a paper, the six-slot board, per-module import that
replaces one slot in place, whole-paper import, and the guards around them (R6, R8-R12)."""

from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    MockEntry,
    ModuleResult,
    Passage,
    Question,
    Test,
    TestAttempt,
    TestModule,
)
from app.models.enums import (
    AttemptStatus,
    ModuleDifficulty,
    QuestionDomain,
    SATModule,
    SATSection,
    TestType,
)
from app.services import paper_import
from app.services.paper_import import PaperImportError, read_module, read_paper, to_html
from tests.conftest import auth_headers


def mc(text: str = "Which choice?", answer: str = "B", **extra) -> dict:
    return {
        "question_type": "multiple_choice",
        "question_text": text,
        "options": [{"id": k, "text": f"Choice {k}"} for k in "ABCD"],
        "correct_answer": answer,
        **extra,
    }


def grid_in(answer, **extra) -> dict:
    return {
        "question_type": "student_produced_response",
        "question_text": "What is x?",
        "correct_answer": answer,
        **extra,
    }


def module(section="reading_writing", name="module_1", difficulty="standard", questions=None):
    return {
        "section": section,
        "module": name,
        "difficulty": difficulty,
        "questions": questions if questions is not None else [mc(), mc(answer="C")],
    }


async def new_mock(client: AsyncClient, token: str, **body) -> dict:
    response = await client.post(
        "/api/v1/tests/mock", json={"title": "October mock", **body}, headers=auth_headers(token)
    )
    assert response.status_code == 201, response.text
    return response.json()


async def put(client: AsyncClient, token: str, test_id: int, body) -> object:
    return await client.post(
        f"/api/v1/tests/{test_id}/modules/import", json=body, headers=auth_headers(token)
    )


async def slot_questions(session: AsyncSession, module_id: int) -> list[Question]:
    session.expire_all()
    result = await session.execute(
        select(Question).where(Question.module_id == module_id).order_by(Question.question_number)
    )
    return list(result.scalars().all())


# === Reading a file (no database) ===


class TestReadingAFile:
    def test_plain_text_becomes_paragraphs_and_html_is_kept(self):
        assert to_html("One\nline\n\nTwo") == "<p>One<br>line</p><p>Two</p>"
        assert to_html("x < 3") == "<p>x &lt; 3</p>"
        assert to_html("<p>Already <b>HTML</b></p>") == "<p>Already <b>HTML</b></p>"
        assert to_html("Costs &#36;5") == "<p>Costs &#36;5</p>"

    def test_a_good_module_is_read_with_its_domain_and_answers_normalised(self):
        read = read_module(
            module(
                "math",
                "module_2",
                "HARDER",
                [
                    grid_in(3.5, domain="Problem-Solving and Data Analysis"),
                    {**mc(answer=["B"]), "question_type": "multiple_choice_math", "domain": "algebra"},
                ],
            )
        )
        assert read is not None
        assert read.slot == (SATSection.MATH, SATModule.MODULE_2, ModuleDifficulty.HARDER)
        assert read.questions[0].correct_answer == ["3.5"]
        assert read.questions[0].domain == QuestionDomain.PROBLEM_SOLVING_DATA_ANALYSIS
        assert read.questions[0].options is None
        assert read.questions[1].domain == QuestionDomain.ALGEBRA

    def test_every_mistake_is_listed_by_question(self):
        bad = module(
            questions=[
                mc(position=1),
                mc(answer="E"),
                mc(domain="algebra"),
                grid_in("4", options=[{"id": "A", "text": "4"}]),
                {"question_type": "essay", "question_text": ""},
                mc(options=[{"id": "A", "text": "x"}, {"id": "A", "text": "y"}]),
                grid_in(True),
            ]
        )
        with pytest.raises(PaperImportError) as refused:
            read_module(bad)
        errors = refused.value.errors
        assert any(e.startswith("Question 1: remove position") for e in errors)
        assert any(e.startswith("Question 2:") and '"E"' in e for e in errors)
        assert any(e.startswith("Question 3:") and "other section" in e for e in errors)
        assert any(e.startswith("Question 4:") and "no options" in e for e in errors)
        assert any(e.startswith("Question 5:") and "question_type" in e for e in errors)
        assert any(e.startswith("Question 5:") and "question_text" in e for e in errors)
        assert any(e.startswith("Question 6:") and "two options" in e for e in errors)
        assert any(e.startswith("Question 7:") and "correct_answer" in e for e in errors)

    def test_module_1_is_always_standard_and_scales_come_in_pairs(self):
        with pytest.raises(PaperImportError) as refused:
            read_module({**module(difficulty="harder"), "scale_min": 200})
        assert "Module 1 is always standard." in refused.value.errors
        assert any("scale_min and scale_max" in e for e in refused.value.errors)

    def test_a_whole_paper_file_needs_modules_and_complete_routes(self):
        with pytest.raises(PaperImportError) as flat:
            read_paper({"questions": [mc()]})
        assert "module by module" in flat.value.message

        with pytest.raises(PaperImportError) as partial:
            read_paper({"modules": [module(), module(name="module_2", difficulty="easier")]})
        assert any("complete route" in e for e in partial.value.errors)

        with pytest.raises(PaperImportError) as twice:
            read_paper({"modules": [module(), module()]})
        assert any("appears twice" in e for e in twice.value.errors)

        break_minutes, read = read_paper(
            {
                "break_minutes": 5,
                "modules": [
                    module(),
                    module(name="module_2", difficulty="easier"),
                    module(name="module_2", difficulty="harder"),
                    module("math", questions=[]),  # empty modules are left out
                ],
            }
        )
        assert break_minutes == 5 and len(read) == 3


# === The API ===


class TestCreatingAPaper:
    async def test_admin_creates_a_draft_paper_with_its_code(
        self, client: AsyncClient, admin_token, user_token, test_admin
    ):
        created = await new_mock(client, admin_token, require_call=True)
        assert created["is_mock"] is True
        assert created["mock_status"] == "draft"
        assert created["test_type"] == "full_test"
        assert created["is_published"] is False
        assert created["require_queue"] is True and created["require_call"] is True
        assert created["review_on_submit"] is False
        assert len(created["mock_code"]) == 6

        student = await client.post(
            "/api/v1/tests/mock", json={"title": "x"}, headers=auth_headers(user_token)
        )
        assert student.status_code == 403
        blank = await client.post(
            "/api/v1/tests/mock", json={"title": "  "}, headers=auth_headers(admin_token)
        )
        assert blank.status_code == 422

        patched = await client.patch(
            f"/api/v1/tests/{created['id']}",
            json={"require_queue": False, "require_call": None},
            headers=auth_headers(admin_token),
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["require_queue"] is False
        assert patched.json()["require_call"] is True

    async def test_a_new_paper_shows_six_empty_slots(self, client: AsyncClient, admin_token):
        paper = await new_mock(client, admin_token)
        response = await client.get(
            f"/api/v1/tests/{paper['id']}/paper", headers=auth_headers(admin_token)
        )
        assert response.status_code == 200, response.text
        state = response.json()
        assert [s["section"] for s in state["sections"]] == ["reading_writing", "math"]
        for section in state["sections"]:
            assert section["route"] == {"state": "empty", "note": ""}
            assert [(s["module"], s["difficulty"]) for s in section["slots"]] == [
                ("module_1", "standard"),
                ("module_2", "easier"),
                ("module_2", "harder"),
            ]
            assert all(s["module_id"] is None for s in section["slots"])
        assert state["launchable"] is False
        assert state["blocks"] == ["The paper has no questions yet."]
        assert state["total_minutes"] is None and state["entered"] is False

    async def test_the_prompt_is_written_for_the_slot(self, client: AsyncClient, admin_token):
        paper = await new_mock(client, admin_token)
        url = f"/api/v1/tests/{paper['id']}/import-prompt"
        harder = await client.get(
            url,
            params={"section": "math", "module": "module_2", "difficulty": "harder"},
            headers=auth_headers(admin_token),
        )
        assert harder.status_code == 200, harder.text
        assert '"difficulty": "harder"' in harder.json()["prompt"]
        assert "module_1" not in harder.json()["prompt"]
        assert harder.json()["lead"].startswith("Paste this into ChatGPT")
        impossible = await client.get(
            url,
            params={"section": "math", "module": "module_1", "difficulty": "harder"},
            headers=auth_headers(admin_token),
        )
        assert impossible.status_code == 422


class TestImportingAModule:
    async def test_import_fills_the_slot_and_updates_the_board(
        self, client: AsyncClient, db_session: AsyncSession, admin_token
    ):
        paper = await new_mock(client, admin_token)
        body = module(
            questions=[
                mc("Line one\n\nLine two", domain="Craft and Structure", image_note="A bar chart"),
                mc(passage="The passage.", explanation="Because."),
                mc(passage="The passage.", options=[
                    {"id": "A", "text": "", "image_note": "Graph A"},
                    {"id": "B", "text": "Choice B"},
                ]),
            ]
        )
        response = await put(client, admin_token, paper["id"], body)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["questions_created"] == 3 and result["replaced"] is False
        state = result["paper"]
        rw = state["sections"][0]
        assert rw["route"]["state"] == "partial"
        assert rw["slots"][0]["question_count"] == 3
        assert rw["slots"][0]["time_limit_minutes"] == 32
        assert state["total_minutes"] == 32 and state["total_questions"] == 3
        assert state["launchable"] is True
        assert state["notes"] == ["Reading and Writing: The section ends after Module 1."]

        first, second, third = await slot_questions(db_session, result["module_id"])
        assert first.question_text == "<p>[IMAGE: A bar chart]</p><p>Line one</p><p>Line two</p>"
        assert first.domain == QuestionDomain.CRAFT_AND_STRUCTURE
        assert first.correct_answer == ["B"]
        assert second.explanation == "<p>Because.</p>"
        assert second.passage_id is not None and second.passage_id == third.passage_id
        assert third.options[0]["text"] == "[IMAGE: Graph A]"
        test = await db_session.get(Test, paper["id"])
        assert test.time_limit_minutes == 32

    async def test_reimport_replaces_the_slot_in_place_and_keeps_figures(
        self, client: AsyncClient, db_session: AsyncSession, admin_token
    ):
        paper = await new_mock(client, admin_token)
        first_import = await put(
            client, admin_token, paper["id"], module(questions=[mc(passage="Old"), mc(), mc()])
        )
        module_id = first_import.json()["module_id"]
        before = await slot_questions(db_session, module_id)
        before[0].question_image_url = "https://cdn.example/fig1.png"
        before[1].options = [
            {"id": "A", "text": "", "image_url": "https://cdn.example/a.png", "image_alt": "A"},
            *before[1].options[1:],
        ]
        before[0].times_answered = 7
        await db_session.commit()
        old_passage = before[0].passage_id

        again = await put(
            client,
            admin_token,
            paper["id"],
            module(
                questions=[
                    mc("New first", passage="New", image_note="ignored: a figure is kept"),
                    mc("New second", options=[
                        {"id": "A", "text": "", "image_note": "Graph"},
                        {"id": "B", "text": "b"},
                    ]),
                ]
            ),
        )
        assert again.status_code == 200, again.text
        assert again.json()["module_id"] == module_id
        assert again.json()["replaced"] is True

        after = await slot_questions(db_session, module_id)
        assert [q.id for q in after] == [before[0].id, before[1].id]
        assert [q.question_number for q in after] == [1, 2]
        assert after[0].question_text == "<p>New first</p>"
        assert after[0].question_image_url == "https://cdn.example/fig1.png"
        assert after[0].times_answered == 0
        assert after[0].passage_id == old_passage
        passage = await db_session.get(Passage, old_passage)
        assert passage.content == "<p>New</p>"
        assert after[1].options[0] == {
            "id": "A", "text": "", "image_url": "https://cdn.example/a.png", "image_alt": "A"
        }
        assert await db_session.get(Question, before[2].id) is None

    async def test_a_bad_file_is_refused_with_the_list_of_problems(
        self, client: AsyncClient, admin_token
    ):
        paper = await new_mock(client, admin_token)
        response = await put(
            client, admin_token, paper["id"], module(questions=[mc(), mc(answer="Z")])
        )
        assert response.status_code == 422
        detail = response.json()["detail"]
        assert detail["message"].startswith("The file has problems")
        assert detail["errors"] == [
            'Question 2: correct_answer "Z" is not one of the option ids (A, B, C, D).'
        ]
        empty = await put(client, admin_token, paper["id"], module(questions=[]))
        assert empty.status_code == 422

    async def test_whole_paper_import_replaces_the_paper(
        self, client: AsyncClient, db_session: AsyncSession, admin_token
    ):
        paper = await new_mock(client, admin_token)
        stray = await put(
            client, admin_token, paper["id"], module("math", "module_2", "standard")
        )
        assert stray.status_code == 200
        full = {
            "break_minutes": 15,
            "modules": [
                module(),
                module(name="module_2", difficulty="easier"),
                module(name="module_2", difficulty="harder"),
                {**module("math"), "time_limit_minutes": 40},
                module("math", "module_2", "easier"),
                module("math", "module_2", "harder"),
            ],
        }
        response = await client.post(
            f"/api/v1/tests/{paper['id']}/import", json=full, headers=auth_headers(admin_token)
        )
        assert response.status_code == 200, response.text
        assert response.json() == {"questions_created": 12, "modules_created": 6, "replaced": True}

        state = (
            await client.get(
                f"/api/v1/tests/{paper['id']}/paper", headers=auth_headers(admin_token)
            )
        ).json()
        assert [s["route"]["state"] for s in state["sections"]] == ["complete", "complete"]
        assert all(len(s["slots"]) == 3 for s in state["sections"])  # the stray is gone
        assert state["total_minutes"] == 32 + 32 + 40 + 35 + 15
        assert state["break_minutes"] == 15
        db_session.expire_all()
        modules = (
            await db_session.execute(
                select(TestModule).where(TestModule.test_id == paper["id"])
            )
        ).scalars().all()
        assert sorted(m.order_index for m in modules) == list(range(6))
        assert (await db_session.get(Test, paper["id"])).time_limit_minutes == 154

        flat = await client.post(
            f"/api/v1/tests/{paper['id']}/import",
            json={"questions": [mc()]},
            headers=auth_headers(admin_token),
        )
        assert flat.status_code == 422


class TestGuards:
    async def test_nothing_changes_once_someone_has_entered(
        self, client: AsyncClient, db_session: AsyncSession, admin_token, test_user
    ):
        paper = await new_mock(client, admin_token)
        imported = await put(client, admin_token, paper["id"], module())
        db_session.add(MockEntry(test_id=paper["id"], user_id=test_user.id, display_id="ABC234"))
        await db_session.commit()

        again = await put(client, admin_token, paper["id"], module())
        assert again.status_code == 409
        assert "entered" in again.json()["detail"]
        delete = await client.delete(
            f"/api/v1/tests/modules/{imported.json()['module_id']}",
            headers=auth_headers(admin_token),
        )
        assert delete.status_code == 409
        state = await client.get(
            f"/api/v1/tests/{paper['id']}/paper", headers=auth_headers(admin_token)
        )
        assert state.json()["entered"] is True

    async def test_an_open_paper_is_never_blocked_or_emptied(
        self, client: AsyncClient, db_session: AsyncSession, admin_token
    ):
        paper = await new_mock(client, admin_token)
        ids = {}
        for name, difficulty in (
            ("module_1", "standard"), ("module_2", "easier"), ("module_2", "harder")
        ):
            response = await put(client, admin_token, paper["id"], module(name=name, difficulty=difficulty))
            ids[difficulty if name == "module_2" else "m1"] = response.json()["module_id"]
        test = await db_session.get(Test, paper["id"])
        test.mock_status = "active"
        await db_session.commit()

        blocked = await client.delete(
            f"/api/v1/tests/modules/{ids['easier']}", headers=auth_headers(admin_token)
        )
        assert blocked.status_code == 409
        assert "harder Module 2 needs an easier" in blocked.json()["detail"]

        harder = await client.delete(
            f"/api/v1/tests/modules/{ids['harder']}", headers=auth_headers(admin_token)
        )
        assert harder.status_code == 204
        easier = await client.delete(
            f"/api/v1/tests/modules/{ids['easier']}", headers=auth_headers(admin_token)
        )
        assert easier.status_code == 204
        last = await client.delete(
            f"/api/v1/tests/modules/{ids['m1']}", headers=auth_headers(admin_token)
        )
        assert last.status_code == 409
        assert "without modules" in last.json()["detail"]

        db_session.expire_all()
        test = await db_session.get(Test, paper["id"])
        assert test.time_limit_minutes == 32

    async def test_a_paper_holds_at_most_200_questions(self, client: AsyncClient, admin_token):
        paper = await new_mock(client, admin_token)
        big = [mc() for _ in range(120)]
        first = await put(client, admin_token, paper["id"], module(questions=big))
        assert first.status_code == 200
        second = await put(
            client, admin_token, paper["id"], module("math", questions=[mc() for _ in range(81)])
        )
        assert second.status_code == 409
        assert "201 questions" in second.json()["detail"]
        # Re-importing the same slot counts the new file, not old + new
        again = await put(client, admin_token, paper["id"], module(questions=big))
        assert again.status_code == 200

    async def test_practice_tests_are_not_imported_and_sat_modules_stay(
        self, client: AsyncClient, db_session: AsyncSession, admin_token, test_user
    ):
        test = Test(title="Practice", test_type=TestType.FULL_TEST, is_published=True)
        db_session.add(test)
        await db_session.flush()
        row = TestModule(
            test_id=test.id,
            section=SATSection.MATH,
            module=SATModule.MODULE_1,
            difficulty=ModuleDifficulty.STANDARD,
            time_limit_minutes=35,
            order_index=0,
        )
        db_session.add(row)
        await db_session.flush()
        attempt = TestAttempt(
            user_id=test_user.id,
            test_id=test.id,
            status=AttemptStatus.COMPLETED,
            started_at=datetime.now(UTC),
        )
        db_session.add(attempt)
        await db_session.flush()
        db_session.add(ModuleResult(attempt_id=attempt.id, module_id=row.id))
        await db_session.commit()

        response = await put(client, admin_token, test.id, module("math"))
        assert response.status_code == 409
        delete = await client.delete(
            f"/api/v1/tests/modules/{row.id}", headers=auth_headers(admin_token)
        )
        assert delete.status_code == 409
        missing = await put(client, admin_token, 999999, module())
        assert missing.status_code == 404

    async def test_board_writes_keep_the_paper_length_and_order(
        self, client: AsyncClient, db_session: AsyncSession, admin_token
    ):
        paper = await new_mock(client, admin_token)
        math = await put(client, admin_token, paper["id"], module("math"))
        rw = await put(client, admin_token, paper["id"], module())
        assert rw.json()["paper"]["total_minutes"] == 32 + 35 + 10

        patched = await client.patch(
            f"/api/v1/tests/modules/{math.json()['module_id']}",
            json={"time_limit_minutes": 40},
            headers=auth_headers(admin_token),
        )
        assert patched.status_code == 200, patched.text
        brk = await client.patch(
            f"/api/v1/tests/{paper['id']}", json={"break_minutes": 0},
            headers=auth_headers(admin_token),
        )
        assert brk.status_code == 200
        assert brk.json()["time_limit_minutes"] == 32 + 40

        clash = await client.patch(
            f"/api/v1/tests/modules/{math.json()['module_id']}",
            json={"section": "reading_writing"},
            headers=auth_headers(admin_token),
        )
        assert clash.status_code == 409
        db_session.expire_all()
        modules = await paper_import.load_modules(db_session, paper["id"])
        assert [(m.section, m.order_index) for m in modules] == [
            (SATSection.READING_WRITING, 0),
            (SATSection.MATH, 1),
        ]
