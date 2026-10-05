"""Phase 4 of the mock brief: edit one question, its pictures, the freeze gates on every
path that writes a mock paper, who may fetch a picture, and duplicate (R13, R14)."""

from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    FigureBlob,
    MockEntry,
    ModuleResult,
    Passage,
    Question,
    Test,
    TestAttempt,
    TestModule,
)
from app.models.enums import AttemptStatus
from app.models.mock import MockEntryStatus
from app.services import paper_edit
from tests.conftest import auth_headers
from tests.test_mock_import import mc, module, new_mock, put, slot_questions

PNG = b"\x89PNG\r\n\x1a\n" + b"\x01" * 64
JPEG = b"\xff\xd8\xff\xe0" + b"\x02" * 64


async def paper_with(client: AsyncClient, token: str, questions: list[dict], **slot) -> tuple:
    paper = await new_mock(client, token)
    response = await put(client, token, paper["id"], module(questions=questions, **slot))
    assert response.status_code == 200, response.text
    return paper, response.json()["module_id"]


async def upload(
    client: AsyncClient, token: str, question_id: int, place: str, content: bytes = PNG
):
    return await client.put(
        f"/api/v1/tests/questions/{question_id}/figure",
        params={"place": place},
        files={"file": ("figure.png", content, "image/png")},
        headers=auth_headers(token),
    )


async def save(client: AsyncClient, token: str, question_id: int, body: dict):
    return await client.put(
        f"/api/v1/tests/questions/{question_id}/mock-question",
        json=body,
        headers=auth_headers(token),
    )


async def board(client: AsyncClient, token: str, test_id: int) -> dict:
    response = await client.get(f"/api/v1/tests/{test_id}/paper", headers=auth_headers(token))
    assert response.status_code == 200, response.text
    return response.json()


async def blob_count(session: AsyncSession, test_id: int) -> int:
    return await session.scalar(
        select(func.count()).select_from(FigureBlob).where(FigureBlob.test_id == test_id)
    )


def rel(url: str) -> str:
    assert url.startswith("/api/v1/figures/"), url
    return url


# === One question at a time ===


class TestEditingOneQuestion:
    async def test_add_appends_to_the_slot_under_the_import_rules(
        self, client: AsyncClient, db_session: AsyncSession, admin_token, user_token, test_full_sat
    ):
        _, module_id = await paper_with(client, admin_token, [mc(), mc()])
        url = f"/api/v1/tests/modules/{module_id}/mock-questions"

        added = await client.post(
            url, json=mc("Third", passage="The passage."), headers=auth_headers(admin_token)
        )
        assert added.status_code == 201, added.text
        assert added.json()["question_number"] == 3
        assert added.json()["question_text"] == "<p>Third</p>"
        assert added.json()["passage"]["content"] == "<p>The passage.</p>"

        bad = await client.post(url, json=mc(answer="Z"), headers=auth_headers(admin_token))
        assert bad.status_code == 422
        assert bad.json()["detail"]["errors"] == [
            'The question: correct_answer "Z" is not one of the option ids (A, B, C, D).'
        ]
        student = await client.post(url, json=mc(), headers=auth_headers(user_token))
        assert student.status_code == 403
        missing = await client.post(
            "/api/v1/tests/modules/999999/mock-questions",
            json=mc(),
            headers=auth_headers(admin_token),
        )
        assert missing.status_code == 404
        practice_module = await db_session.scalar(
            select(TestModule.id).where(TestModule.test_id == test_full_sat.id).limit(1)
        )
        practice = await client.post(
            f"/api/v1/tests/modules/{practice_module}/mock-questions",
            json=mc(),
            headers=auth_headers(admin_token),
        )
        assert practice.status_code == 409
        assert [q.question_number for q in await slot_questions(db_session, module_id)] == [
            1,
            2,
            3,
        ]

    async def test_save_keeps_the_place_and_the_pictures(
        self, client: AsyncClient, db_session: AsyncSession, admin_token
    ):
        paper, module_id = await paper_with(client, admin_token, [mc(), mc("Second")])
        first, _ = await slot_questions(db_session, module_id)
        question = (await upload(client, admin_token, first.id, "question")).json()
        with_option = (await upload(client, admin_token, first.id, "option:A")).json()
        picture = question["question_image_url"]

        saved = await save(
            client,
            admin_token,
            first.id,
            mc("Changed", answer="D", image_note="now a figure is there", domain="algebra"),
        )
        assert saved.status_code == 422  # a Math domain in a Reading and Writing slot
        saved = await save(
            client,
            admin_token,
            first.id,
            mc("Changed", answer="D", image_note="a figure is kept", explanation="Why."),
        )
        assert saved.status_code == 200, saved.text
        body = saved.json()
        assert body["question_number"] == 1
        assert body["question_text"] == "<p>Changed</p>"  # no placeholder over a picture
        assert body["question_image_url"] == picture
        assert body["options"][0]["image_url"] == with_option["options"][0]["image_url"]
        assert body["correct_answer"] == ["D"]
        assert body["explanation"] == "<p>Why.</p>"
        assert await blob_count(db_session, paper["id"]) == 2

    async def test_an_edit_to_a_shared_passage_never_changes_the_other_question(
        self, client: AsyncClient, db_session: AsyncSession, admin_token
    ):
        _, module_id = await paper_with(
            client, admin_token, [mc(passage="Shared"), mc(passage="Shared")]
        )
        first, second = await slot_questions(db_session, module_id)
        assert first.passage_id == second.passage_id
        shared = first.passage_id

        saved = await save(client, admin_token, first.id, mc(passage="Changed"))
        assert saved.status_code == 200, saved.text
        first, second = await slot_questions(db_session, module_id)
        own = first.passage_id
        assert own != shared and second.passage_id == shared
        assert (await db_session.get(Passage, shared)).content == "<p>Shared</p>"
        assert (await db_session.get(Passage, own)).content == "<p>Changed</p>"

        dropped = await save(client, admin_token, first.id, mc())
        assert dropped.status_code == 200
        assert dropped.json()["passage_id"] is None
        db_session.expire_all()
        assert await db_session.get(Passage, own) is None  # nothing uses it

    async def test_delete_numbers_the_rest_again_and_keeps_the_last(
        self, client: AsyncClient, db_session: AsyncSession, admin_token
    ):
        _, module_id = await paper_with(client, admin_token, [mc("1"), mc("2"), mc("3")])
        one, two, three = await slot_questions(db_session, module_id)

        gone = await client.delete(
            f"/api/v1/tests/questions/{two.id}", headers=auth_headers(admin_token)
        )
        assert gone.status_code == 204, gone.text
        rest = await slot_questions(db_session, module_id)
        assert [(q.id, q.question_number) for q in rest] == [(one.id, 1), (three.id, 2)]

        await client.delete(f"/api/v1/tests/questions/{one.id}", headers=auth_headers(admin_token))
        last = await client.delete(
            f"/api/v1/tests/questions/{three.id}", headers=auth_headers(admin_token)
        )
        assert last.status_code == 409
        assert "only question" in last.json()["detail"]

    async def test_the_generic_routes_keep_a_mock_papers_order(
        self, client: AsyncClient, db_session: AsyncSession, admin_token
    ):
        _, module_id = await paper_with(client, admin_token, [mc(), mc()])
        first, _ = await slot_questions(db_session, module_id)

        created = await client.post(
            f"/api/v1/tests/modules/{module_id}/questions",
            json={
                "question_number": 99,
                "question_type": "multiple_choice",
                "question_text": "Extra",
                "options": [{"id": "A", "text": "a"}, {"id": "B", "text": "b"}],
                "correct_answer": ["A"],
            },
            headers=auth_headers(admin_token),
        )
        assert created.status_code == 201, created.text
        assert created.json()["question_number"] == 3

        moved = await client.patch(
            f"/api/v1/tests/questions/{first.id}",
            json={"question_number": 2},
            headers=auth_headers(admin_token),
        )
        assert moved.status_code == 409
        same = await client.patch(
            f"/api/v1/tests/questions/{first.id}",
            json={"question_number": 1, "question_text": "<p>Fixed</p>"},
            headers=auth_headers(admin_token),
        )
        assert same.status_code == 200, same.text
        assert same.json()["question_text"] == "<p>Fixed</p>"

        bulk = await client.post(
            "/api/v1/questions/bulk",
            json={"module_id": module_id, "questions": []},
            headers=auth_headers(admin_token),
        )
        assert bulk.status_code == 409
        assert "board" in bulk.json()["detail"]


# === Freezes ===


class TestFreezes:
    async def test_a_queued_student_freezes_the_shape_but_not_the_text(
        self, client: AsyncClient, db_session: AsyncSession, admin_token, test_user
    ):
        user_id = test_user.id
        paper, module_id = await paper_with(client, admin_token, [mc(), mc()])
        first, second = await slot_questions(db_session, module_id)
        db_session.add(MockEntry(test_id=paper["id"], user_id=user_id, display_id="QUE234"))
        await db_session.commit()

        added = await client.post(
            f"/api/v1/tests/modules/{module_id}/mock-questions",
            json=mc(),
            headers=auth_headers(admin_token),
        )
        assert added.status_code == 409 and "entered" in added.json()["detail"]
        deleted = await client.delete(
            f"/api/v1/tests/questions/{second.id}", headers=auth_headers(admin_token)
        )
        assert deleted.status_code == 409

        assert (await save(client, admin_token, first.id, mc("Fixed key", "C"))).status_code == 200
        assert (await upload(client, admin_token, first.id, "question")).status_code == 200
        state = await board(client, admin_token, paper["id"])
        assert state["entered"] is True and state["content_frozen"] is False
        assert state["figure_count"] == 1 and state["max_figures"] == 80

    @pytest.mark.parametrize("how", ["started", "closed", "attempt"])
    async def test_a_started_student_or_a_closed_paper_freezes_the_text(
        self, client: AsyncClient, db_session: AsyncSession, admin_token, test_user, how
    ):
        user_id = test_user.id
        paper, module_id = await paper_with(
            client, admin_token, [mc(passage="Text"), mc(passage="Text")]
        )
        first, _ = await slot_questions(db_session, module_id)
        first_id = first.id
        test = await db_session.get(Test, paper["id"])
        if how == "started":
            db_session.add(
                MockEntry(
                    test_id=test.id,
                    user_id=user_id,
                    display_id="RUN234",
                    status=MockEntryStatus.IN_PROGRESS,
                )
            )
        elif how == "closed":
            test.mock_status = "expired"
        else:
            db_session.add(
                TestAttempt(
                    user_id=user_id,
                    test_id=test.id,
                    status=AttemptStatus.IN_PROGRESS,
                    started_at=datetime.now(UTC),
                )
            )
        await db_session.commit()

        refused = await save(client, admin_token, first.id, mc("Late fix"))
        assert refused.status_code == 409
        detail = refused.json()["detail"]
        assert detail.endswith("Duplicate it to build a corrected paper.")
        assert ("closed" if how == "closed" else "started") in detail
        assert (await upload(client, admin_token, first.id, "question")).status_code == 409
        figure_gone = await client.delete(
            f"/api/v1/tests/questions/{first.id}/figure",
            params={"place": "question"},
            headers=auth_headers(admin_token),
        )
        assert figure_gone.status_code == 409
        patched = await client.patch(
            f"/api/v1/tests/questions/{first.id}",
            json={"correct_answer": ["A"]},
            headers=auth_headers(admin_token),
        )
        assert patched.status_code == 409
        passage = await client.patch(
            f"/api/v1/passages/{first.passage_id}",
            json={"content": "Rewritten"},
            headers=auth_headers(admin_token),
        )
        assert passage.status_code == 409
        imported = await put(client, admin_token, paper["id"], module())
        assert imported.status_code == 409

        state = await board(client, admin_token, paper["id"])
        assert state["content_frozen"] is True and state["content_frozen_reason"]
        db_session.expire_all()
        assert (await db_session.get(Question, first_id)).question_text == "<p>Which choice?</p>"


# === Pictures ===


class TestPictures:
    async def test_a_picture_takes_the_placeholders_place_and_is_served_to_staff(
        self, client: AsyncClient, db_session: AsyncSession, admin_token
    ):
        options = [
            {"id": "A", "text": "", "image_note": "Graph A"},
            {"id": "B", "text": "Choice B"},
        ]
        paper, module_id = await paper_with(
            client, admin_token, [mc("Look", image_note="A chart", options=options), mc()]
        )
        first, _ = await slot_questions(db_session, module_id)
        assert "[IMAGE: A chart]" in first.question_text

        question = await upload(client, admin_token, first.id, "question")
        assert question.status_code == 200, question.text
        picture = rel(question.json()["question_image_url"])
        assert question.json()["question_text"] == "<p>Look</p>"

        choice = await upload(client, admin_token, first.id, "option:A", JPEG)
        assert choice.status_code == 200, choice.text
        option = choice.json()["options"][0]
        assert option["text"] == "" and rel(option["image_url"]) != picture

        served = await client.get(picture, headers=auth_headers(admin_token))
        assert served.status_code == 200
        assert served.content == PNG
        assert served.headers["content-type"] == "image/png"
        assert served.headers["x-content-type-options"] == "nosniff"
        assert "sandbox" in served.headers["content-security-policy"]
        assert served.headers["cache-control"].startswith("private")

        replaced = await upload(client, admin_token, first.id, "question", JPEG)
        assert replaced.json()["question_image_url"] != picture
        assert (await client.get(picture, headers=auth_headers(admin_token))).status_code == 404
        assert await blob_count(db_session, paper["id"]) == 2

        removed = await client.delete(
            f"/api/v1/tests/questions/{first.id}/figure",
            params={"place": "option:A"},
            headers=auth_headers(admin_token),
        )
        assert removed.status_code == 200, removed.text
        assert removed.json()["options"][0]["image_url"] is None
        assert await blob_count(db_session, paper["id"]) == 1
        assert (await board(client, admin_token, paper["id"]))["figure_count"] == 1

    async def test_bad_pictures_are_refused(
        self, client: AsyncClient, db_session: AsyncSession, admin_token, user_token
    ):
        paper, module_id = await paper_with(client, admin_token, [mc(), mc()])
        first, _ = await slot_questions(db_session, module_id)

        svg = await upload(client, admin_token, first.id, "question", b"<svg onload=x>")
        assert svg.status_code == 415
        huge = await upload(
            client, admin_token, first.id, "question", PNG + b"\0" * paper_edit.MAX_FIGURE_BYTES
        )
        assert huge.status_code == 413
        nowhere = await upload(client, admin_token, first.id, "footer")
        assert nowhere.status_code == 422
        no_choice = await upload(client, admin_token, first.id, "option:Z")
        assert no_choice.status_code == 409
        student = await upload(client, user_token, first.id, "question")
        assert student.status_code == 403
        assert await blob_count(db_session, paper["id"]) == 0

    async def test_a_passage_picture_is_copied_before_it_changes_another_question(
        self, client: AsyncClient, db_session: AsyncSession, admin_token
    ):
        _, module_id = await paper_with(
            client, admin_token, [mc(passage="Shared"), mc(passage="Shared")]
        )
        first, second = await slot_questions(db_session, module_id)
        response = await upload(client, admin_token, first.id, "passage")
        assert response.status_code == 200, response.text
        figures = response.json()["passage"]["figures"]
        assert len(figures) == 1 and rel(figures[0]["url"])

        first, second = await slot_questions(db_session, module_id)
        assert first.passage_id != second.passage_id
        assert (await db_session.get(Passage, second.passage_id)).figures is None
        assert (await db_session.get(Passage, first.passage_id)).content == "<p>Shared</p>"

    async def test_a_paper_holds_a_limited_number_of_pictures(
        self, client: AsyncClient, db_session: AsyncSession, admin_token, monkeypatch
    ):
        monkeypatch.setattr(paper_edit, "MAX_FIGURES", 2)
        _, module_id = await paper_with(client, admin_token, [mc(), mc()])
        first, _ = await slot_questions(db_session, module_id)
        assert (await upload(client, admin_token, first.id, "question")).status_code == 200
        assert (await upload(client, admin_token, first.id, "option:A")).status_code == 200
        full = await upload(client, admin_token, first.id, "option:B")
        assert full.status_code == 409 and "up to 2 pictures" in full.json()["detail"]
        # Replacing one is not adding one
        assert (await upload(client, admin_token, first.id, "question", JPEG)).status_code == 200

    async def test_pictures_go_with_their_question_slot_or_reimport(
        self, client: AsyncClient, db_session: AsyncSession, admin_token
    ):
        paper, module_id = await paper_with(client, admin_token, [mc(), mc(), mc()])
        one, two, three = await slot_questions(db_session, module_id)
        for question in (one, two, three):
            assert (await upload(client, admin_token, question.id, "question")).status_code == 200
        assert await blob_count(db_session, paper["id"]) == 3

        await client.delete(
            f"/api/v1/tests/questions/{three.id}", headers=auth_headers(admin_token)
        )
        assert await blob_count(db_session, paper["id"]) == 2

        again = await put(client, admin_token, paper["id"], module(questions=[mc("Only")]))
        assert again.status_code == 200, again.text
        assert await blob_count(db_session, paper["id"]) == 1  # the first keeps its picture

        gone = await client.delete(
            f"/api/v1/tests/modules/{module_id}", headers=auth_headers(admin_token)
        )
        assert gone.status_code == 204, gone.text
        assert await blob_count(db_session, paper["id"]) == 0


# === Who sees a picture ===


class TestWhoSeesAPicture:
    async def test_a_student_sees_the_module_they_sit_and_a_released_review(
        self, client: AsyncClient, db_session: AsyncSession, admin_token, user_token, test_user
    ):
        user_id = test_user.id
        paper, module_id = await paper_with(client, admin_token, [mc(), mc()])
        other = await put(
            client, admin_token, paper["id"], module(name="module_2", difficulty="easier")
        )
        other_id = other.json()["module_id"]
        first, _ = await slot_questions(db_session, module_id)
        picture = (await upload(client, admin_token, first.id, "question")).json()[
            "question_image_url"
        ]

        async def fetch() -> int:
            return (await client.get(picture, headers=auth_headers(user_token))).status_code

        assert await fetch() == 404  # never started

        attempt = TestAttempt(
            user_id=user_id,
            test_id=paper["id"],
            status=AttemptStatus.IN_PROGRESS,
            started_at=datetime.now(UTC),
            current_module_id=other_id,
        )
        db_session.add(attempt)
        await db_session.commit()
        assert await fetch() == 404  # sitting another module

        attempt.current_module_id = module_id
        await db_session.commit()
        assert await fetch() == 200

        attempt.status = AttemptStatus.COMPLETED
        attempt.current_module_id = None
        db_session.add(ModuleResult(attempt_id=attempt.id, module_id=module_id))
        await db_session.commit()
        db_session.expire(attempt)  # the route's session is this one; forget its stale results
        assert await fetch() == 404  # finished, but the review is held

        test = await db_session.get(Test, paper["id"])
        test.mock_status = "expired"
        test.review_released = True
        await db_session.commit()
        assert await fetch() == 200

    async def test_unknown_or_malformed_keys_and_anonymous_callers_get_nothing(
        self, client: AsyncClient, admin_token
    ):
        unknown = await client.get("/api/v1/figures/" + "0" * 32, headers=auth_headers(admin_token))
        assert unknown.status_code == 404
        malformed = await client.get("/api/v1/figures/NOT-A-KEY", headers=auth_headers(admin_token))
        assert malformed.status_code == 404
        anonymous = await client.get("/api/v1/figures/" + "0" * 32)
        assert anonymous.status_code in (401, 403)

    async def test_an_explanation_picture_waits_for_the_review(
        self, client: AsyncClient, db_session: AsyncSession, admin_token, user_token, test_user
    ):
        user_id = test_user.id
        paper, module_id = await paper_with(client, admin_token, [mc(), mc()])
        first, _ = await slot_questions(db_session, module_id)
        key = "ab" * 16
        db_session.add(
            FigureBlob(
                storage_key=key,
                test_id=paper["id"],
                content_type="image/png",
                byte_size=len(PNG),
                sha256="0" * 64,
                data=PNG,
            )
        )
        first.explanation_image_url = paper_edit.figure_url(key)
        attempt = TestAttempt(
            user_id=user_id,
            test_id=paper["id"],
            status=AttemptStatus.IN_PROGRESS,
            started_at=datetime.now(UTC),
            current_module_id=module_id,
        )
        db_session.add(attempt)
        await db_session.commit()

        url = paper_edit.figure_url(key)
        assert (await client.get(url, headers=auth_headers(user_token))).status_code == 404

        attempt.status = AttemptStatus.COMPLETED
        db_session.add(ModuleResult(attempt_id=attempt.id, module_id=module_id))
        test = await db_session.get(Test, paper["id"])
        test.mock_status = "expired"
        test.review_released = True
        await db_session.commit()
        db_session.expire(attempt)  # the route's session is this one; forget its stale results
        assert (await client.get(url, headers=auth_headers(user_token))).status_code == 200


# === Duplicate (R14) ===


class TestDuplicate:
    async def test_a_closed_paper_copies_into_a_new_draft_with_its_pictures(
        self, client: AsyncClient, db_session: AsyncSession, admin_token, test_admin
    ):
        admin_id = test_admin.id
        paper = await new_mock(client, admin_token, require_call=True)
        rw = await put(
            client,
            admin_token,
            paper["id"],
            module(questions=[mc("One", passage="Shared"), mc("Two", passage="Shared"), mc()]),
        )
        module_id = rw.json()["module_id"]
        await put(
            client, admin_token, paper["id"], module("math", questions=[mc(domain="algebra")])
        )
        one, two, three = await slot_questions(db_session, module_id)
        one_passage = one.passage_id
        one_picture = (await upload(client, admin_token, one.id, "question")).json()[
            "question_image_url"
        ]
        two_choice = (await upload(client, admin_token, two.id, "option:B", JPEG)).json()[
            "options"
        ][1]["image_url"]
        three.question_image_url = paper_edit.figure_url("f" * 32)  # its bytes are gone
        three.question_image_alt = "lost"
        three.times_answered = 9
        test = await db_session.get(Test, paper["id"])
        test.mock_status = "expired"
        test.review_released = True
        test.meeting_url = "https://meet.example/abc"
        await db_session.commit()

        response = await client.post(
            f"/api/v1/tests/{paper['id']}/duplicate", headers=auth_headers(admin_token)
        )
        assert response.status_code == 201, response.text
        copy = response.json()
        assert copy["id"] != paper["id"]
        assert copy["title"] == "October mock (copy)"
        assert copy["mock_status"] == "draft" and copy["is_mock"] is True
        assert copy["is_published"] is False and copy["review_released"] is False
        assert copy["mock_code"] and copy["mock_code"] != paper["mock_code"]
        assert copy["require_call"] is True

        db_session.expire_all()
        copied = await db_session.get(Test, copy["id"])
        assert copied.owner_id == admin_id
        assert copied.meeting_url is None and copied.launched_at is None
        modules = (
            (
                await db_session.execute(
                    select(TestModule)
                    .where(TestModule.test_id == copy["id"])
                    .order_by(TestModule.order_index)
                )
            )
            .scalars()
            .all()
        )
        assert [(m.section, m.module, m.difficulty) for m in modules] == [
            ("reading_writing", "module_1", "standard"),
            ("math", "module_1", "standard"),
        ]
        c_one, c_two, c_three = await slot_questions(db_session, modules[0].id)
        assert [q.question_text for q in (c_one, c_two, c_three)] == [
            "<p>One</p>",
            "<p>Two</p>",
            "<p>Which choice?</p>",
        ]
        assert c_one.passage_id == c_two.passage_id != one_passage
        assert c_three.question_image_url is None and c_three.question_image_alt is None
        assert c_three.times_answered == 0

        new_picture = rel(c_one.question_image_url)
        assert new_picture != one_picture
        served = await client.get(new_picture, headers=auth_headers(admin_token))
        assert served.status_code == 200 and served.content == PNG
        assert c_two.options[1]["image_url"] not in (None, two_choice)
        assert await blob_count(db_session, copy["id"]) == 2
        assert await blob_count(db_session, paper["id"]) == 2  # the original is untouched

        # The copy is a draft nobody entered, so it can be fixed
        assert (await save(client, admin_token, c_one.id, mc("Fixed"))).status_code == 200

    async def test_the_title_and_who_may_copy(
        self, client: AsyncClient, admin_token, user_token, test_full_sat
    ):
        paper = await new_mock(client, admin_token, title="T" * 200)
        url = f"/api/v1/tests/{paper['id']}/duplicate"
        long = await client.post(url, headers=auth_headers(admin_token))
        assert long.status_code == 201
        assert len(long.json()["title"]) == 200 and long.json()["title"].endswith(" (copy)")
        named = await client.post(
            url, json={"title": "  Retake  "}, headers=auth_headers(admin_token)
        )
        assert named.json()["title"] == "Retake"
        blank = await client.post(url, json={"title": "   "}, headers=auth_headers(admin_token))
        assert blank.json()["title"].endswith(" (copy)")

        assert (await client.post(url, headers=auth_headers(user_token))).status_code == 403
        practice = await client.post(
            f"/api/v1/tests/{test_full_sat.id}/duplicate", headers=auth_headers(admin_token)
        )
        assert practice.status_code == 409
