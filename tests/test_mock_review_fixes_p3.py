"""Phase 3 review fixes: the module routes on a mock paper, a passage kept with its own
question on re-import, imported HTML cleaned to an allow-list, math kept out of the HTML
reading, and NUL characters dropped."""

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Passage, Test
from app.models.enums import SATSection
from app.services.html_clean import clean_html
from app.services.paper_import import read_module, read_paper, read_question, to_html
from tests.conftest import auth_headers
from tests.test_mock_edit import paper_with, upload
from tests.test_mock_import import mc, module, put, slot_questions


def bare_module(section="reading_writing", name="module_2", difficulty="standard", minutes=32):
    return {
        "section": section,
        "module": name,
        "difficulty": difficulty,
        "time_limit_minutes": minutes,
    }


async def add_module(client: AsyncClient, token: str, test_id: int, body: dict):
    return await client.post(
        f"/api/v1/tests/{test_id}/modules", json=body, headers=auth_headers(token)
    )


async def patch_module(client: AsyncClient, token: str, module_id: int, body: dict):
    return await client.patch(
        f"/api/v1/tests/modules/{module_id}", json=body, headers=auth_headers(token)
    )


async def open_paper(session: AsyncSession, test_id: int) -> None:
    test = await session.get(Test, test_id)
    test.mock_status = "active"
    await session.commit()


# === Module routes ===


class TestModuleRoutes:
    async def test_an_empty_module_is_added_to_a_draft_but_not_to_an_open_paper(
        self, client: AsyncClient, db_session: AsyncSession, admin_token
    ):
        paper, _ = await paper_with(client, admin_token, [mc()])
        added = await add_module(client, admin_token, paper["id"], bare_module())
        assert added.status_code == 201, added.text
        assert added.json()["test_id"] == paper["id"]

        await open_paper(db_session, paper["id"])
        refused = await add_module(
            client, admin_token, paper["id"], bare_module(difficulty="harder")
        )
        assert refused.status_code == 409
        assert "Import them into the slot instead" in refused.json()["detail"]

    async def test_a_module_runs_1_to_180_minutes(self, client: AsyncClient, admin_token):
        paper, module_id = await paper_with(client, admin_token, [mc()])
        for minutes in (0, 181):
            response = await patch_module(
                client, admin_token, module_id, {"time_limit_minutes": minutes}
            )
            assert response.status_code == 422, minutes
        too_long = await add_module(client, admin_token, paper["id"], bare_module(minutes=500))
        assert too_long.status_code == 422

        fine = await patch_module(client, admin_token, module_id, {"time_limit_minutes": 45})
        assert fine.status_code == 200, fine.text
        assert fine.json()["time_limit_minutes"] == 45

    async def test_a_module_with_questions_stays_in_its_section(
        self, client: AsyncClient, admin_token
    ):
        paper, module_id = await paper_with(client, admin_token, [mc()])
        moved = await patch_module(client, admin_token, module_id, {"section": "math"})
        assert moved.status_code == 409
        assert "other section" in moved.json()["detail"]

        empty = await add_module(client, admin_token, paper["id"], bare_module())
        assert empty.status_code == 201, empty.text
        empty_moved = await patch_module(
            client, admin_token, empty.json()["id"], {"section": "math"}
        )
        assert empty_moved.status_code == 200, empty_moved.text
        assert empty_moved.json()["section"] == "math"

    async def test_an_open_paper_keeps_at_least_one_question(
        self, client: AsyncClient, db_session: AsyncSession, admin_token
    ):
        paper, filled_id = await paper_with(client, admin_token, [mc()])
        empty = await add_module(
            client, admin_token, paper["id"], bare_module(section="math", name="module_1")
        )
        assert empty.status_code == 201, empty.text
        await open_paper(db_session, paper["id"])

        refused = await client.delete(
            f"/api/v1/tests/modules/{filled_id}", headers=auth_headers(admin_token)
        )
        assert refused.status_code == 409
        assert "without questions" in refused.json()["detail"]


# === Re-import ===


class TestReimport:
    async def test_a_passage_picture_stays_with_its_question_when_an_earlier_passage_goes(
        self, client: AsyncClient, db_session: AsyncSession, admin_token
    ):
        paper, module_id = await paper_with(
            client, admin_token, [mc(passage="First"), mc(passage="Second")]
        )
        _, second = await slot_questions(db_session, module_id)
        response = await upload(client, admin_token, second.id, "passage")
        assert response.status_code == 200, response.text
        passage_id = response.json()["passage_id"]
        figure_url = response.json()["passage"]["figures"][0]["url"]

        again = await put(
            client, admin_token, paper["id"], module(questions=[mc(), mc(passage="Second")])
        )
        assert again.status_code == 200, again.text
        first, second = await slot_questions(db_session, module_id)
        assert first.passage_id is None
        assert second.passage_id == passage_id
        passage = await db_session.get(Passage, passage_id)
        assert passage.content == "<p>Second</p>"
        assert [f["url"] for f in passage.figures] == [figure_url]


# === Imported HTML ===


class TestCleaningHtml:
    def test_scripts_handlers_and_unknown_tags_are_dropped(self):
        assert clean_html('<p onclick="x()">Hi<script>alert(1)</script></p>') == "<p>Hi</p>"
        assert clean_html("<svg onload=alert(1)><circle/></svg>ok") == "ok"
        assert clean_html("<img src=x onerror=alert(1)>text") == "text"
        assert clean_html('<a href="javascript:alert(1)">link</a>') == "link"
        assert clean_html("<style>p { color: red }</style><b>bold</b>") == "<b>bold</b>"
        assert clean_html("<!-- note --><iframe src=x></iframe>done") == "done"

    def test_text_is_escaped_and_open_tags_are_closed(self):
        assert clean_html("<p>1 &lt; 2 & <b>3") == "<p>1 &lt; 2 &amp; <b>3</b></p>"
        assert clean_html("<p>&lt;script&gt;</p>") == "<p>&lt;script&gt;</p>"

    def test_a_table_cell_keeps_only_a_sane_span(self):
        assert (
            clean_html("<table><tr><td colspan='2' style='x'>A</td></tr></table>")
            == '<table><tr><td colspan="2">A</td></tr></table>'
        )
        assert clean_html('<td rowspan="999">x</td>') == "<td>x</td>"
        assert clean_html('<td colspan="2;x">x</td>') == "<td>x</td>"

    def test_cleaning_twice_changes_nothing(self):
        once = clean_html('<p>a <i>b</i><br/><x>c</x> &amp; <td colspan="3">d')
        assert clean_html(once) == once

    def test_an_imported_question_is_cleaned(self):
        read = read_module(
            module(
                questions=[
                    mc(
                        text='<p>Pick<img src=x onerror="alert(1)"></p>',
                        passage="<div>Text<script>steal()</script></div>",
                        options=[{"id": k, "text": f"<b onmouseover=x()>{k}</b>"} for k in "ABCD"],
                    )
                ]
            )
        )
        question = read.questions[0]
        assert question.question_text == "<p>Pick</p>"
        assert question.passage == "<div>Text</div>"
        assert question.options[0]["text"] == "<b>A</b>"


class TestMathAndProse:
    def test_signs_inside_math_stay_math(self):
        assert to_html(r"Solve \(3x-2<7\).") == r"<p>Solve \(3x-2\lt 7\).</p>"
        assert to_html(r"<p>If \(x>2\)</p>") == r"<p>If \(x\gt 2\)</p>"

    def test_display_math_is_never_broken_by_a_line_break(self):
        assert to_html("\\[a\nb\\]") == "<p>\\[a b\\]</p>"

    def test_signs_in_prose_are_text_not_html(self):
        assert to_html("a<b and c>d") == "<p>a&lt;b and c&gt;d</p>"
        assert to_html("One<br>two") == "One<br>two"


class TestNul:
    def test_a_nul_character_is_dropped_everywhere(self):
        read = read_module(module(questions=[mc(text="Wh\x00ich?", passage="Pa\x00ssage")]))
        assert read.questions[0].question_text == "<p>Which?</p>"
        assert read.questions[0].passage == "<p>Passage</p>"

        question = read_question(
            {**mc(), "question_text\x00": "Fir\x00st"}, SATSection.READING_WRITING
        )
        assert question.question_text == "<p>First</p>"

        _, paper = read_paper(
            {"modules": [module(questions=[mc(text="Pa\x00per")]), module(name="module_2")]}
        )
        assert paper[0].questions[0].question_text == "<p>Paper</p>"
