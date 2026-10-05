"""Phase 6 of the mock brief: sitting the paper on the server's clock, through the exam
page's routes (R17, R18, R20, R21, R22). All time travel goes through `frozen`."""

from datetime import timedelta

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from app.models import (
    FigureBlob,
    MockEntry,
    MockEvent,
    ModuleResult,
    Passage,
    Question,
    TestAttempt,
    TestModule,
)
from app.models.enums import AttemptStatus, QuestionType
from app.models.mock import MockEntryStatus
from app.services import mock_queue, paper_edit, sitting_db
from app.services.mock_events import utc
from tests.conftest import T0, auth_headers
from tests.test_mock_gate import PNG, get_paper, hand_in_paper
from tests.test_mock_queue import (
    PAPER_MINUTES,
    act,
    close,
    entry_of,
    events,
    fresh,
    get_queue,
    joined,
    me,
    open_paper,
    started,
    when,
)

# What the exam page must never see, anywhere in its JSON (H12). An option's `id` is
# its letter, the one id a student answers with: the scan checks it is only that.
NOT_FOR_THE_PAGE = {
    "id",
    "question_id",
    "passage_id",
    "correct_answer",
    "explanation",
    "difficulty",
    "domain",
    "skill_tags",
}


def minutes(n: float, seconds: int = 0) -> timedelta:
    return timedelta(minutes=n, seconds=seconds)


# === Setting up ===


async def sat_down(
    client: AsyncClient, db: AsyncSession, admin_token: str, user_id: int, token: str
) -> tuple[int, int, int]:
    """A launched paper with no queue, joined and started at the frozen now:
    (test id, attempt id, entry id)."""
    test_id, code = await open_paper(client, db, admin_token, require_queue=False)
    await joined(client, token, code)
    attempt_id = (await started(client, token, test_id))["attempt_id"]
    entry_id = (await entry_of(db, test_id, user_id)).id
    return test_id, attempt_id, entry_id


async def slot_modules(db: AsyncSession, test_id: int) -> list[int]:
    """The paper's module ids in slot order (FULL_ROUTE): RW M1, RW M2 easier and harder,
    Math M1, Math M2 easier and harder."""
    rows = await db.execute(
        select(TestModule.id).where(TestModule.test_id == test_id).order_by(TestModule.order_index)
    )
    return list(rows.scalars().all())


async def name_questions(db: AsyncSession, test_id: int) -> list[list[int]]:
    """Name each question after its slot, "Slot 2 question 1", so a page shows which
    module it serves. Returns each slot's question ids, in order."""
    slots = []
    for slot, module_id in enumerate(await slot_modules(db, test_id)):
        questions = (
            (
                await db.execute(
                    select(Question)
                    .where(Question.module_id == module_id)
                    .order_by(Question.question_number)
                )
            )
            .scalars()
            .all()
        )
        for question in questions:
            question.question_text = f"Slot {slot} question {question.question_number}"
        slots.append([q.id for q in questions])
    await db.commit()
    return slots


async def save(client: AsyncClient, token: str, test_id: int, step: int, answers: dict) -> Response:
    return await client.put(
        f"/api/v1/mock/{test_id}/answers",
        json={"step": step, "answers": answers},
        headers=auth_headers(token),
    )


async def submit(client: AsyncClient, token: str, test_id: int, step: int) -> Response:
    return await client.post(
        f"/api/v1/mock/{test_id}/submit", params={"step": step}, headers=auth_headers(token)
    )


async def resume(client: AsyncClient, token: str, test_id: int) -> Response:
    return await client.post(f"/api/v1/mock/{test_id}/end-break", headers=auth_headers(token))


def refused(response: Response, code: str) -> None:
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == code, response.text


async def rows_of(db: AsyncSession, attempt_id: int) -> list[ModuleResult]:
    rows = await db.execute(
        select(ModuleResult)
        .where(ModuleResult.attempt_id == attempt_id)
        .order_by(ModuleResult.id)
        .execution_options(populate_existing=True)
    )
    return list(rows.scalars().all())


async def marked(db: AsyncSession, attempt_id: int) -> list[tuple[int, timedelta, bool]]:
    """(module id, when it was marked after T0, auto) for each module marked."""
    return [
        (r.module_id, utc(r.completed_at) - T0, r.is_auto_submitted)
        for r in await rows_of(db, attempt_id)
    ]


async def sheet_of(db: AsyncSession, attempt_id: int) -> dict[str, str]:
    return (await fresh(db, TestAttempt, attempt_id)).answer_sheet or {}


async def timed_events(
    db: AsyncSession, entry_id: int
) -> list[tuple[str, int | None, str | None, timedelta]]:
    """The entry's log from its start on, each event with its time after T0."""
    rows = await db.execute(
        select(MockEvent.kind, MockEvent.actor_id, MockEvent.note, MockEvent.created_at)
        .where(MockEvent.entry_id == entry_id)
        .order_by(MockEvent.id)
    )
    log = [(kind, actor, note, utc(at) - T0) for kind, actor, note, at in rows.all()]
    kinds = [kind for kind, _, _, _ in log]
    return log[kinds.index("started") :] if "started" in kinds else log


async def one_clock_runs(db: AsyncSession, attempt_id: int) -> TestAttempt:
    """H9: while the sitting is in progress, a module or the break is on, never both
    and never neither."""
    attempt = await fresh(db, TestAttempt, attempt_id)
    if attempt.status == AttemptStatus.IN_PROGRESS:
        assert (attempt.current_module_id is None) != (attempt.on_break_until is None)
        assert (attempt.current_module_id is None) == (attempt.module_deadline_at is None)
        assert attempt.deadline_at is not None
    return attempt


def leaks(value: object, path: str = "paper") -> list[str]:
    """Every key anywhere in `value` the exam page must not see, by its path."""
    found = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "options" and isinstance(item, list):
                for n, option in enumerate(item):
                    assert set(option) == {"id", "text", "image_url"}, option
                    assert option["id"] in ("A", "B", "C", "D"), option
                    rest = {k: v for k, v in option.items() if k != "id"}
                    found.extend(leaks(rest, f"{path}.options[{n}]"))
                continue
            if key in NOT_FOR_THE_PAGE:
                found.append(f"{path}.{key}")
            found.extend(leaks(item, f"{path}.{key}"))
    elif isinstance(value, list):
        for n, item in enumerate(value):
            found.extend(leaks(item, f"{path}[{n}]"))
    return found


# === 1. The clock through the API ===


class TestClockThroughTheApi:
    async def test_reading_walks_the_whole_paper_at_anchored_times(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        admin_token,
        test_user,
        user_token,
        frozen,
    ):
        user_id = test_user.id
        test_id, attempt_id, entry_id = await sat_down(
            client, db_session, admin_token, user_id, user_token
        )
        slots = await slot_modules(db_session, test_id)

        # Reading and Writing Module 1 ran out at 32; the read hands it in there
        frozen.set(T0 + minutes(40))
        paper = await get_paper(client, user_token, test_id)
        assert (paper["phase"], paper["step"]) == ("module", 1)
        assert when(paper["module_deadline_at"]) == T0 + minutes(64)
        assert paper["remaining_seconds"] == 24 * 60
        assert paper["module"]["label"] == "Section 1, Module 2: Reading and Writing"
        assert paper["module"]["first_position"] == 3
        assert await marked(db_session, attempt_id) == [(slots[0], minutes(32), True)]
        [row] = await rows_of(db_session, attempt_id)
        assert (row.answered_count, row.time_spent_seconds) == (0, 32 * 60)

        # Two hours in: Module 2 at 64, the break to 74, Math Module 1 to 109
        frozen.set(T0 + minutes(120))
        paper = await get_paper(client, user_token, test_id)
        assert (paper["phase"], paper["step"]) == ("module", 3)
        assert paper["module"]["label"] == "Section 2, Module 2: Math"
        assert when(paper["module_deadline_at"]) == T0 + minutes(144)
        # Nothing answered: both Module 2s are the easier ones
        assert await marked(db_session, attempt_id) == [
            (slots[0], minutes(32), True),
            (slots[1], minutes(64), True),
            (slots[3], minutes(109), True),
        ]

        # Past the end: finished at 144, not at the read
        frozen.set(T0 + minutes(150))
        paper = await get_paper(client, user_token, test_id)
        assert (paper["phase"], paper["status"], paper["step"]) == ("finished", "submitted", 4)
        assert paper["total_score"] is not None
        assert paper["attempt_id"] == attempt_id
        assert paper["remaining_seconds"] == 0
        assert (await marked(db_session, attempt_id))[-1] == (slots[4], minutes(144), True)
        attempt = await fresh(db_session, TestAttempt, attempt_id)
        assert attempt.status == AttemptStatus.COMPLETED
        assert attempt.is_auto_submitted is True
        assert utc(attempt.completed_at) == T0 + minutes(144)
        assert (await entry_of(db_session, test_id, user_id)).status == "submitted"

        # Each step is logged when it happened, by nobody, not when a read found it
        assert await timed_events(db_session, entry_id) == [
            ("started", user_id, None, minutes(0)),
            ("module_submitted", None, None, minutes(32)),
            ("module_submitted", None, None, minutes(64)),
            ("break_started", None, None, minutes(64)),
            ("break_ended", None, None, minutes(74)),
            ("module_submitted", None, None, minutes(109)),
            ("module_submitted", None, None, minutes(144)),
            ("auto_submitted", None, None, minutes(144)),
        ]

    async def test_a_refresh_never_adds_time(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        admin_token,
        test_user,
        user_token,
        frozen,
    ):
        test_id, attempt_id, _ = await sat_down(
            client, db_session, admin_token, test_user.id, user_token
        )
        frozen.set(T0 + minutes(10, seconds=30))
        first = await get_paper(client, user_token, test_id)
        second = await get_paper(client, user_token, test_id)
        assert first["remaining_seconds"] == second["remaining_seconds"] == 21 * 60 + 30
        assert when(first["module_deadline_at"]) == when(second["module_deadline_at"])
        assert when(first["module_deadline_at"]) == T0 + minutes(32)
        # Nor does the lobby, or starting again
        assert (await me(client, user_token, test_id)).json()["remaining_seconds"] == 21 * 60 + 30
        again = await started(client, user_token, test_id)
        assert again["attempt_id"] == attempt_id
        assert when(again["module_deadline_at"]) == T0 + minutes(32)
        assert when(again["deadline_at"]) == T0 + minutes(PAPER_MINUTES)
        assert again["remaining_seconds"] == 21 * 60 + 30

    async def test_an_early_hand_in_opens_the_next_module_at_once(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        admin_token,
        test_user,
        user_token,
        frozen,
    ):
        user_id = test_user.id
        test_id, attempt_id, entry_id = await sat_down(
            client, db_session, admin_token, user_id, user_token
        )
        slots = await slot_modules(db_session, test_id)
        frozen.set(T0 + minutes(10))

        paper = await hand_in_paper(client, user_token, test_id)

        assert (paper["phase"], paper["step"]) == ("module", 1)
        assert when(paper["module_deadline_at"]) == T0 + minutes(42)
        assert paper["remaining_seconds"] == 32 * 60
        assert paper["answers"] == {}
        assert await marked(db_session, attempt_id) == [(slots[0], minutes(10), False)]
        [row] = await rows_of(db_session, attempt_id)
        assert (row.answered_count, row.correct_count, row.time_spent_seconds) == (2, 2, 600)
        # Both right: the harder Module 2
        attempt = await fresh(db_session, TestAttempt, attempt_id)
        assert attempt.current_module_id == slots[2]
        # The student's own hand-in carries their name
        assert ("module_submitted", user_id, None, minutes(10)) in await timed_events(
            db_session, entry_id
        )

    async def test_a_late_hand_in_within_the_grace_marks_at_the_deadline(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        admin_token,
        test_user,
        user_token,
        frozen,
    ):
        test_id, attempt_id, _ = await sat_down(
            client, db_session, admin_token, test_user.id, user_token
        )
        slots = await slot_modules(db_session, test_id)
        frozen.set(T0 + minutes(32, seconds=3))

        paper = await hand_in_paper(client, user_token, test_id)

        assert (paper["phase"], paper["step"]) == ("module", 1)
        # Module 2 opened at 32, not at the click
        assert when(paper["module_deadline_at"]) == T0 + minutes(64)
        assert paper["remaining_seconds"] == 32 * 60 - 3
        assert await marked(db_session, attempt_id) == [(slots[0], minutes(32), False)]
        [row] = await rows_of(db_session, attempt_id)
        assert (row.answered_count, row.time_spent_seconds) == (2, 32 * 60)


# === 2. Extra time ===


class TestExtension:
    async def test_extra_time_before_the_start_lengthens_every_module(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
        frozen,
    ):
        admin_id, user_id = test_admin.id, test_user.id
        test_id, code = await open_paper(client, db_session, admin_token, require_queue=False)
        await joined(client, user_token, code)
        entry_id = (await entry_of(db_session, test_id, user_id)).id
        slots = await slot_modules(db_session, test_id)
        response = await act(client, admin_token, test_id, entry_id, "extend", minutes=36)
        assert response.status_code == 200, response.text

        state = await started(client, user_token, test_id)
        attempt_id = state["attempt_id"]

        # Each module gets 36 x its minutes / 144: Reading and Writing 32 + 8
        assert when(state["deadline_at"]) == T0 + minutes(PAPER_MINUTES + 36)
        assert when(state["module_deadline_at"]) == T0 + minutes(40)
        paper = await get_paper(client, user_token, test_id)
        assert paper["module"]["minutes"] == 40
        assert paper["remaining_seconds"] == 40 * 60

        frozen.set(T0 + minutes(41))
        paper = await get_paper(client, user_token, test_id)
        assert paper["module"]["minutes"] == 40
        assert when(paper["module_deadline_at"]) == T0 + minutes(80)

        # The break keeps its 10 minutes (80 to 90); Math gets 35 + 8.75, shown as 44
        frozen.set(T0 + minutes(95))
        paper = await get_paper(client, user_token, test_id)
        assert paper["module"]["label"] == "Section 2, Module 1: Math"
        assert paper["module"]["minutes"] == 44
        assert when(paper["module_deadline_at"]) == T0 + minutes(133, seconds=45)

        frozen.set(T0 + minutes(200))
        paper = await get_paper(client, user_token, test_id)
        assert paper["phase"] == "finished"
        assert await marked(db_session, attempt_id) == [
            (slots[0], minutes(40), True),
            (slots[1], minutes(80), True),
            (slots[3], minutes(133, seconds=45), True),
            (slots[4], minutes(177, seconds=30), True),
        ]
        attempt = await fresh(db_session, TestAttempt, attempt_id)
        assert utc(attempt.completed_at) == T0 + minutes(177, seconds=30)
        assert ("extended", admin_id, "+36 min") in await events(db_session, entry_id)

    async def test_extra_time_mid_module_moves_both_deadlines(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
        frozen,
    ):
        admin_id = test_admin.id
        test_id, _, entry_id = await sat_down(
            client, db_session, admin_token, test_user.id, user_token
        )
        frozen.set(T0 + minutes(10))

        response = await act(client, admin_token, test_id, entry_id, "extend", minutes=12)

        assert response.status_code == 200, response.text
        paper = await get_paper(client, user_token, test_id)
        # The paper by all 12; the module by its share, 12 x 32 / 144 = 2 min 40 s
        assert when(paper["deadline_at"]) == T0 + minutes(PAPER_MINUTES + 12)
        assert when(paper["module_deadline_at"]) == T0 + minutes(34, seconds=40)
        assert paper["remaining_seconds"] == 24 * 60 + 40
        assert paper["module"]["minutes"] == 35
        assert ("extended", admin_id, "+12 min", minutes(10)) in await timed_events(
            db_session, entry_id
        )

        # The next module opens with its share too
        frozen.set(T0 + minutes(20))
        paper = await hand_in_paper(client, user_token, test_id)
        assert when(paper["module_deadline_at"]) == T0 + minutes(54, seconds=40)

    @pytest.mark.parametrize("read_before_the_start", [False, True])
    async def test_extra_time_takes_the_attempt_before_the_entry(
        self,
        db_engine,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
        frozen,
        monkeypatch: pytest.MonkeyPatch,
        read_before_the_start: bool,
    ):
        """Lock order test, attempt, entry: extend never writes the entry and then waits
        on the attempt, even for a student who started while it read the entry. On
        Postgres that wait is a deadlock with the student's /paper, which holds the
        attempt and then touches the entry."""
        test_id, attempt_id, entry_id = await sat_down(
            client, db_session, admin_token, test_user.id, user_token
        )
        test = await mock_queue.lock_paper(db_session, test_id, share=True)
        entry = await fresh(db_session, MockEntry, entry_id)
        if read_before_the_start:
            # As the request read the entry just before the student's start committed
            set_committed_value(entry, "status", MockEntryStatus.APPROVED.value)
            set_committed_value(entry, "attempt_id", None)
        trail: list[str] = []
        load_sitting = sitting_db.load_sitting

        async def locking(*args, **kwargs):
            trail.append("lock the attempt")
            return await load_sitting(*args, **kwargs)

        def written(conn, cursor, statement, parameters, context, executemany):
            # Every UPDATE of the entry counts: on Postgres one that waited on the row
            # keeps it locked even when its WHERE no longer matches
            if statement.startswith(f"UPDATE {MockEntry.__tablename__} "):
                trail.append("write the entry" if cursor.rowcount else "try the entry")

        monkeypatch.setattr(sitting_db, "load_sitting", locking)
        event.listen(db_engine.sync_engine, "after_cursor_execute", written)
        frozen.set(T0 + minutes(1))
        try:
            await mock_queue.extend(db_session, test, entry, 36, None, test_admin)
        finally:
            event.remove(db_engine.sync_engine, "after_cursor_execute", written)

        assert trail == ["lock the attempt", "write the entry"]
        assert (await fresh(db_session, MockEntry, entry_id)).extension_minutes == 36
        attempt = await fresh(db_session, TestAttempt, attempt_id)
        # Given once: the paper by all 36, the open module by 36 x 32 / 144 = 8
        assert utc(attempt.deadline_at) == T0 + minutes(PAPER_MINUTES + 36)
        assert utc(attempt.module_deadline_at) == T0 + minutes(40)
        assert [e for e in await events(db_session, entry_id) if e[0] == "extended"] == [
            ("extended", test_admin.id, "+36 min")
        ]


# === 3. The break (H6) ===


async def to_the_break(client: AsyncClient, token: str, test_id: int, frozen) -> dict:
    """Hand in Reading and Writing at 5 and at 10: the break runs from 10 to 20."""
    frozen.set(T0 + minutes(5))
    await hand_in_paper(client, token, test_id)
    frozen.set(T0 + minutes(10))
    paper = await hand_in_paper(client, token, test_id)
    assert paper["phase"] == "break", paper
    return paper


class TestBreakThroughTheApi:
    async def test_the_break_takes_no_saves_or_hand_ins(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        admin_token,
        test_user,
        user_token,
        frozen,
    ):
        test_id, attempt_id, _ = await sat_down(
            client, db_session, admin_token, test_user.id, user_token
        )
        slots = await name_questions(db_session, test_id)
        paper = await to_the_break(client, user_token, test_id, frozen)

        assert paper["step"] == 2
        assert when(paper["on_break_until"]) == T0 + minutes(20)
        assert paper["remaining_seconds"] == 10 * 60
        assert paper["next_label"] == "Section 2, Module 1: Math"
        assert paper["module"] is None and paper["questions"] is None
        assert paper["module_deadline_at"] is None
        assert paper["answers"] == {}
        attempt = await fresh(db_session, TestAttempt, attempt_id)
        assert attempt.current_module_id is None
        assert attempt.module_deadline_at is None
        assert utc(attempt.on_break_until) == T0 + minutes(20)
        lobby = (await me(client, user_token, test_id)).json()
        assert lobby["phase"] == "break"
        assert when(lobby["on_break_until"]) == T0 + minutes(20)

        frozen.set(T0 + minutes(12))
        refused(await save(client, user_token, test_id, 2, {"5": "B"}), "on_break")
        refused(await submit(client, user_token, test_id, 2), "on_break")
        # A late click from Module 2 answers with the break and does nothing
        late = await submit(client, user_token, test_id, 1)
        assert late.status_code == 200, late.text
        assert late.json()["phase"] == "break"
        assert len(await rows_of(db_session, attempt_id)) == 2
        # Nothing reached Math
        assert (await sheet_of(db_session, attempt_id)).keys().isdisjoint(str(q) for q in slots[3])

    async def test_resuming_opens_the_next_module_now_and_only_once(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        admin_token,
        test_user,
        user_token,
        frozen,
    ):
        user_id = test_user.id
        test_id, attempt_id, entry_id = await sat_down(
            client, db_session, admin_token, user_id, user_token
        )
        slots = await slot_modules(db_session, test_id)
        await to_the_break(client, user_token, test_id, frozen)
        frozen.set(T0 + minutes(13))

        response = await resume(client, user_token, test_id)

        assert response.status_code == 200, response.text
        paper = response.json()
        assert (paper["phase"], paper["step"]) == ("module", 2)
        assert paper["module"]["label"] == "Section 2, Module 1: Math"
        assert paper["module"]["first_position"] == 5
        assert when(paper["module_deadline_at"]) == T0 + minutes(48)
        assert paper["on_break_until"] is None
        attempt = await fresh(db_session, TestAttempt, attempt_id)
        assert attempt.current_module_id == slots[3]
        assert attempt.on_break_until is None

        # Again, a minute on: nothing moves
        frozen.set(T0 + minutes(14))
        again = await resume(client, user_token, test_id)
        assert again.status_code == 200, again.text
        assert again.json()["phase"] == "module"
        assert when(again.json()["module_deadline_at"]) == T0 + minutes(48)
        log = await timed_events(db_session, entry_id)
        assert [e for e in log if e[0] == "break_ended"] == [
            ("break_ended", user_id, None, minutes(13))
        ]
        assert len(await rows_of(db_session, attempt_id)) == 2

    async def test_the_break_ends_on_its_own(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        admin_token,
        test_user,
        user_token,
        frozen,
    ):
        test_id, attempt_id, entry_id = await sat_down(
            client, db_session, admin_token, test_user.id, user_token
        )
        slots = await slot_modules(db_session, test_id)
        await to_the_break(client, user_token, test_id, frozen)
        frozen.set(T0 + minutes(21))

        paper = await get_paper(client, user_token, test_id)

        # Math Module 1 opened at the break's end, 20, not at the read
        assert (paper["phase"], paper["step"]) == ("module", 2)
        assert when(paper["module_deadline_at"]) == T0 + minutes(55)
        assert paper["remaining_seconds"] == 34 * 60
        attempt = await fresh(db_session, TestAttempt, attempt_id)
        assert attempt.current_module_id == slots[3]
        assert attempt.on_break_until is None
        assert ("break_ended", None, None, minutes(20)) in await timed_events(db_session, entry_id)


# === 4. Autosave (H7) ===


class TestSaveMerge:
    async def test_a_malformed_save_is_refused(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        admin_token,
        test_user,
        user_token,
        frozen,
    ):
        test_id, attempt_id, _ = await sat_down(
            client, db_session, admin_token, test_user.id, user_token
        )
        for answers in (
            {str(n): "B" for n in range(1, 202)},
            {"a1": "B"},
            {"1": "x" * 101},
            # Digits of another script are not positions
            {"\u0661": "B"},
        ):
            response = await save(client, user_token, test_id, 0, answers)
            assert response.status_code == 422, response.text
        assert await sheet_of(db_session, attempt_id) == {}

        # At the limits it saves
        response = await save(
            client, user_token, test_id, 0, {str(n): "B" for n in range(1, 201)} | {"1": "x" * 100}
        )
        assert response.status_code == 200, response.text

    async def test_a_save_writes_only_the_open_module(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        admin_token,
        test_user,
        user_token,
        frozen,
    ):
        test_id, attempt_id, _ = await sat_down(
            client, db_session, admin_token, test_user.id, user_token
        )
        slots = await name_questions(db_session, test_id)
        frozen.set(T0 + minutes(3))

        response = await save(
            client, user_token, test_id, 0, {"1": "B", "2": "C", "3": "D", "4": "A", "999": "B"}
        )

        assert response.status_code == 200, response.text
        body = response.json()
        assert when(body["saved_at"]) == when(body["server_time"]) == T0 + minutes(3)
        assert body["remaining_seconds"] == 29 * 60
        first, second = slots[0]
        assert await sheet_of(db_session, attempt_id) == {str(first): "B", str(second): "C"}
        assert (await get_paper(client, user_token, test_id))["answers"] == {"1": "B", "2": "C"}

    async def test_a_math_save_leaves_the_reading_answers_alone(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        admin_token,
        test_user,
        user_token,
        frozen,
    ):
        test_id, attempt_id, _ = await sat_down(
            client, db_session, admin_token, test_user.id, user_token
        )
        slots = await name_questions(db_session, test_id)
        await hand_in_paper(client, user_token, test_id, answer="B")
        paper = await hand_in_paper(client, user_token, test_id, answer="C")
        assert paper["phase"] == "break"
        paper = (await resume(client, user_token, test_id)).json()
        reading = {str(q): "B" for q in slots[0]} | {str(q): "C" for q in slots[2]}
        assert await sheet_of(db_session, attempt_id) == reading

        response = await save(client, user_token, test_id, paper["step"], {"5": "A", "6": "7"})
        assert response.status_code == 200, response.text
        math_1, math_2 = slots[3]
        assert await sheet_of(db_session, attempt_id) == reading | {
            str(math_1): "A",
            str(math_2): "7",
        }

        # The whole module each time: 6 left out is cleared, Reading and Writing stays
        response = await save(client, user_token, test_id, paper["step"], {"5": "C"})
        assert response.status_code == 200, response.text
        assert await sheet_of(db_session, attempt_id) == reading | {str(math_1): "C"}

    async def test_clearing_an_answer_removes_it(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        admin_token,
        test_user,
        user_token,
        frozen,
    ):
        test_id, attempt_id, _ = await sat_down(
            client, db_session, admin_token, test_user.id, user_token
        )
        _, second = (await name_questions(db_session, test_id))[0]
        for answers in ({"1": "B", "2": "C"}, {"1": "B"}, {"1": "", "2": "D"}):
            response = await save(client, user_token, test_id, 0, answers)
            assert response.status_code == 200, response.text
        assert await sheet_of(db_session, attempt_id) == {str(second): "D"}
        assert (await get_paper(client, user_token, test_id))["answers"] == {"2": "D"}

    async def test_a_save_lands_until_five_seconds_past_the_deadline(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        admin_token,
        test_user,
        user_token,
        frozen,
    ):
        test_id, attempt_id, _ = await sat_down(
            client, db_session, admin_token, test_user.id, user_token
        )
        slots = await slot_modules(db_session, test_id)

        frozen.set(T0 + minutes(32, seconds=5))
        response = await save(client, user_token, test_id, 0, {"1": "B"})
        assert response.status_code == 200, response.text
        assert response.json()["remaining_seconds"] == 0

        frozen.set(T0 + minutes(32, seconds=6))
        refused(await save(client, user_token, test_id, 0, {"1": "B", "2": "B"}), "time_up")

        # Module 1 was handed in at its deadline with the save that landed, and the
        # refused one never reached Module 2
        assert await marked(db_session, attempt_id) == [(slots[0], minutes(32), True)]
        [row] = await rows_of(db_session, attempt_id)
        assert row.answered_count == 1
        paper = await get_paper(client, user_token, test_id)
        assert (paper["step"], paper["answers"]) == (1, {})

    async def test_a_save_from_a_closed_module_is_refused(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        admin_token,
        test_user,
        user_token,
        frozen,
    ):
        test_id, attempt_id, _ = await sat_down(
            client, db_session, admin_token, test_user.id, user_token
        )
        await hand_in_paper(client, user_token, test_id)
        before = await sheet_of(db_session, attempt_id)

        refused(await save(client, user_token, test_id, 0, {"1": "A", "3": "A"}), "time_up")

        assert await sheet_of(db_session, attempt_id) == before
        assert (await get_paper(client, user_token, test_id))["answers"] == {}


# === 5. Hand-in ===


class TestHandIn:
    async def test_a_repeated_hand_in_does_nothing(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        admin_token,
        test_user,
        user_token,
        frozen,
    ):
        user_id = test_user.id
        test_id, attempt_id, entry_id = await sat_down(
            client, db_session, admin_token, user_id, user_token
        )
        slots = await slot_modules(db_session, test_id)
        frozen.set(T0 + minutes(5))
        assert (await save(client, user_token, test_id, 0, {"1": "B"})).status_code == 200
        first = await submit(client, user_token, test_id, 0)
        assert first.status_code == 200, first.text

        frozen.set(T0 + minutes(6))
        again = await submit(client, user_token, test_id, 0)

        assert again.status_code == 200, again.text
        assert (again.json()["phase"], again.json()["step"]) == ("module", 1)
        assert again.json()["module_deadline_at"] == first.json()["module_deadline_at"]
        assert again.json()["module"] == first.json()["module"]
        assert await marked(db_session, attempt_id) == [(slots[0], minutes(5), False)]
        kinds = [kind for kind, _, _, _ in await timed_events(db_session, entry_id)]
        assert kinds.count("module_submitted") == 1

    async def test_the_last_hand_in_finishes_the_paper(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        admin_token,
        test_user,
        user_token,
        frozen,
    ):
        user_id = test_user.id
        test_id, attempt_id, entry_id = await sat_down(
            client, db_session, admin_token, user_id, user_token
        )
        for n in range(1, 5):
            frozen.set(T0 + minutes(5 * n))
            paper = await hand_in_paper(client, user_token, test_id)
        assert (paper["phase"], paper["status"], paper["step"]) == ("finished", "submitted", 4)
        assert paper["attempt_id"] == attempt_id
        assert paper["total_score"] is not None
        assert paper["total_score"] == paper["reading_writing_score"] + paper["math_score"]
        assert paper["module"] is None and paper["questions"] is None
        assert paper["remaining_seconds"] == 0

        attempt = await fresh(db_session, TestAttempt, attempt_id)
        assert attempt.status == AttemptStatus.COMPLETED
        assert attempt.is_auto_submitted is False
        assert utc(attempt.completed_at) == T0 + minutes(20)
        assert attempt.current_module_id is None and attempt.on_break_until is None
        assert (await entry_of(db_session, test_id, user_id)).status == "submitted"
        log = await timed_events(db_session, entry_id)
        assert log[-1] == ("submitted", user_id, None, minutes(20))
        assert "auto_submitted" not in [kind for kind, _, _, _ in log]

        # The page may ask again: the same finish, nothing moves
        again = await submit(client, user_token, test_id, 4)
        assert again.status_code == 200, again.text
        assert again.json()["phase"] == "finished"
        assert (await resume(client, user_token, test_id)).json()["phase"] == "finished"
        refused(await save(client, user_token, test_id, 4, {"7": "B"}), "finished")
        assert len(await rows_of(db_session, attempt_id)) == 4


# === 6. A clock always runs (H9) ===


class TestStartInvariant:
    async def test_nothing_is_open_before_the_start(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        admin_token,
        test_user,
        user_token,
        frozen,
    ):
        test_id, code = await open_paper(client, db_session, admin_token, require_queue=False)
        await joined(client, user_token, code)

        paper = await get_paper(client, user_token, test_id)

        assert (paper["phase"], paper["status"], paper["step"]) == ("not_started", "approved", 0)
        assert paper["remaining_seconds"] == PAPER_MINUTES * 60
        assert paper["module"] is None and paper["questions"] is None
        assert paper["deadline_at"] is None and paper["module_deadline_at"] is None
        refused(await save(client, user_token, test_id, 0, {"1": "B"}), "not_started")
        refused(await submit(client, user_token, test_id, 0), "not_started")
        refused(await resume(client, user_token, test_id), "not_started")

    async def test_a_module_or_the_break_is_always_on(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        admin_token,
        test_user,
        user_token,
        frozen,
    ):
        test_id, attempt_id, _ = await sat_down(
            client, db_session, admin_token, test_user.id, user_token
        )
        slots = await slot_modules(db_session, test_id)
        attempt = await one_clock_runs(db_session, attempt_id)
        assert attempt.current_module_id == slots[0]
        assert utc(attempt.module_deadline_at) == T0 + minutes(32)
        assert (await get_paper(client, user_token, test_id))["phase"] == "module"

        # Hand-ins, the clock and the break's end in turn, checked after each
        walk = [
            (10, "hand in", "module"),  # Module 2 to 42
            (40, "read", "module"),
            (41, "hand in", "break"),  # to 51
            (45, "read", "break"),
            (52, "read", "module"),  # Math Module 1 from 51 to 86
            (90, "read", "module"),  # Math Module 2 from 86 to 121
            (130, "read", "finished"),
        ]
        for at, action, phase in walk:
            frozen.set(T0 + minutes(at))
            if action == "hand in":
                paper = await hand_in_paper(client, user_token, test_id)
            else:
                paper = await get_paper(client, user_token, test_id)
            assert paper["phase"] == phase, (at, paper)
            await one_clock_runs(db_session, attempt_id)

        attempt = await fresh(db_session, TestAttempt, attempt_id)
        assert attempt.status == AttemptStatus.COMPLETED
        assert attempt.current_module_id is None and attempt.on_break_until is None
        assert utc(attempt.completed_at) == T0 + minutes(121)


# === 7. What the page sees (H12) ===


class TestPaperPayload:
    async def test_the_paper_carries_no_ids_keys_or_explanations(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        admin_token,
        test_user,
        user_token,
        frozen,
    ):
        test_id, code = await open_paper(client, db_session, admin_token, require_queue=False)
        slots = await name_questions(db_session, test_id)
        key = "ab" * 16
        passage = Passage(
            title="A passage",
            content="Read this first.",
            figures=[{"url": paper_edit.figure_url(key), "alt": "A chart", "caption": "Fig. 1"}],
        )
        db_session.add(passage)
        await db_session.flush()
        first = await db_session.get(Question, slots[0][0])
        first.passage_id = passage.id
        first.explanation = "Because the key says so"
        first.skill_tags = ["inference"]
        first.question_image_url = paper_edit.figure_url(key)
        first.question_image_alt = "The chart again"
        # Math Module 1's second question is a grid-in
        grid_in = await db_session.get(Question, slots[3][1])
        grid_in.question_type = QuestionType.STUDENT_PRODUCED_RESPONSE
        grid_in.options = None
        grid_in.correct_answer = ["5"]
        await db_session.commit()
        await joined(client, user_token, code)
        await started(client, user_token, test_id)

        response = await client.get(
            f"/api/v1/mock/{test_id}/paper", headers=auth_headers(user_token)
        )
        assert response.status_code == 200, response.text
        paper = response.json()
        assert leaks(paper) == []
        assert "Because the key says so" not in response.text
        assert "inference" not in response.text
        served = paper["questions"][0]
        assert served["passage"] == {
            "title": "A passage",
            "content": "Read this first.",
            "figures": [{"url": paper_edit.figure_url(key), "alt": "A chart", "caption": "Fig. 1"}],
        }
        assert served["image_url"] == paper_edit.figure_url(key)
        assert served["image_alt"] == "The chart again"
        assert [o["id"] for o in served["options"]] == ["A", "B", "C", "D"]
        assert paper["module"] == {
            "section": "reading_writing",
            "number": 1,
            "label": "Section 1, Module 1: Reading and Writing",
            "minutes": 32,
            "question_count": 2,
            "first_position": 1,
            "calculator": False,
            "has_grid_in": False,
        }

        # Every answer the page gets is the same shape: the break, a hand-in, the finish
        paper = await hand_in_paper(client, user_token, test_id)
        assert leaks(paper) == []
        paper = await hand_in_paper(client, user_token, test_id)
        assert paper["phase"] == "break"
        assert leaks(paper) == []
        paper = (await resume(client, user_token, test_id)).json()
        assert leaks(paper) == []
        assert paper["module"]["calculator"] is True
        assert paper["module"]["has_grid_in"] is True
        assert [(q["type"], q["options"]) for q in paper["questions"]][1] == (
            "student_produced_response",
            None,
        )
        for _ in range(2):
            paper = await hand_in_paper(client, user_token, test_id)
        assert paper["phase"] == "finished"
        assert leaks(paper) == []

    async def test_only_the_open_module_is_served_numbered_on_from_the_last(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        admin_token,
        test_user,
        user_token,
        frozen,
    ):
        test_id, _, _ = await sat_down(client, db_session, admin_token, test_user.id, user_token)
        await name_questions(db_session, test_id)

        paper = await get_paper(client, user_token, test_id)
        assert [(q["position"], q["number"], q["text"]) for q in paper["questions"]] == [
            (1, 1, "Slot 0 question 1"),
            (2, 2, "Slot 0 question 2"),
        ]

        # Both right: the harder Module 2, slot 2
        paper = await hand_in_paper(client, user_token, test_id)
        assert paper["module"]["first_position"] == 3
        assert paper["module"]["question_count"] == 2
        assert [(q["position"], q["number"], q["text"]) for q in paper["questions"]] == [
            (3, 1, "Slot 2 question 1"),
            (4, 2, "Slot 2 question 2"),
        ]

        # Both wrong in Module 1 of Math: the easier Module 2, slot 4, from position 7
        await hand_in_paper(client, user_token, test_id)
        paper = await hand_in_paper(client, user_token, test_id, answer="A")
        assert paper["module"]["label"] == "Section 2, Module 2: Math"
        assert [(q["position"], q["text"]) for q in paper["questions"]] == [
            (7, "Slot 4 question 1"),
            (8, "Slot 4 question 2"),
        ]

    async def test_a_figure_shows_only_while_its_module_is_open(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        admin_token,
        test_user,
        user_token,
        frozen,
    ):
        test_id, code = await open_paper(client, db_session, admin_token, require_queue=False)
        slots = await name_questions(db_session, test_id)
        # Reading and Writing Module 1, the harder Module 2, and Math Module 1
        keys = {0: "ab" * 16, 2: "cd" * 16, 3: "ef" * 16}
        for slot, key in keys.items():
            db_session.add(
                FigureBlob(
                    storage_key=key,
                    test_id=test_id,
                    content_type="image/png",
                    byte_size=len(PNG),
                    sha256="0" * 64,
                    data=PNG,
                )
            )
            question = await db_session.get(Question, slots[slot][0])
            question.question_image_url = paper_edit.figure_url(key)
        await db_session.commit()
        await joined(client, user_token, code)
        await started(client, user_token, test_id)

        async def shown() -> set[int]:
            """The slots whose figure the student can load now."""
            return {
                slot
                for slot, key in keys.items()
                if (
                    await client.get(paper_edit.figure_url(key), headers=auth_headers(user_token))
                ).status_code
                == 200
            }

        assert await shown() == {0}
        await hand_in_paper(client, user_token, test_id)
        assert await shown() == {2}
        await hand_in_paper(client, user_token, test_id)
        # The break: not the next module's, nor the ones handed in
        assert await shown() == set()
        await resume(client, user_token, test_id)
        assert await shown() == {3}
        # Out of time, before any read has walked the clock
        frozen.advance(minutes=35, seconds=6)
        assert await shown() == set()


# === 8. Full screen (H14) ===


class TestFullscreenDuringTheSitting:
    async def test_leaving_full_screen_is_counted_and_changes_nothing_else(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        admin_token,
        test_user,
        user_token,
        frozen,
    ):
        user_id = test_user.id
        test_id, attempt_id, entry_id = await sat_down(
            client, db_session, admin_token, user_id, user_token
        )
        frozen.set(T0 + minutes(5))
        assert (await save(client, user_token, test_id, 0, {"1": "B"})).status_code == 200
        before = await get_paper(client, user_token, test_id)

        response = await client.post(
            f"/api/v1/mock/{test_id}/fullscreen-exit", headers=auth_headers(user_token)
        )

        assert response.status_code == 204, response.text
        entry = await entry_of(db_session, test_id, user_id)
        assert (entry.status, entry.fullscreen_exits) == ("in_progress", 1)
        log = await timed_events(db_session, entry_id)
        assert [e for e in log if e[0] == "fullscreen_exit"] == [
            ("fullscreen_exit", user_id, None, minutes(5))
        ]
        assert await get_paper(client, user_token, test_id) == before
        attempt = await fresh(db_session, TestAttempt, attempt_id)
        assert attempt.status == AttemptStatus.IN_PROGRESS
        assert await rows_of(db_session, attempt_id) == []
        # The paper goes on as it was
        assert (await hand_in_paper(client, user_token, test_id))["step"] == 1


# === 10. Close, on the clock (R20) ===


class TestCloseDuringTheSitting:
    async def test_close_marks_the_open_module_at_now_even_with_nothing_answered(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
        frozen,
    ):
        admin_id, user_id = test_admin.id, test_user.id
        test_id, attempt_id, entry_id = await sat_down(
            client, db_session, admin_token, user_id, user_token
        )
        slots = await slot_modules(db_session, test_id)
        frozen.set(T0 + minutes(10))

        response = await close(client, admin_token, test_id)

        assert response.status_code == 200, response.text
        assert response.json()["handed_in"] == 1
        assert await marked(db_session, attempt_id) == [(slots[0], minutes(10), True)]
        [row] = await rows_of(db_session, attempt_id)
        assert (row.answered_count, row.time_spent_seconds) == (0, 600)
        attempt = await fresh(db_session, TestAttempt, attempt_id)
        assert attempt.status == AttemptStatus.COMPLETED
        assert attempt.is_auto_submitted is True
        assert utc(attempt.completed_at) == T0 + minutes(10)
        assert attempt.reading_writing_scaled_score is not None
        assert attempt.math_scaled_score is None
        assert (await entry_of(db_session, test_id, user_id)).status == "submitted"
        # The close marked the module: that step is the closer's
        assert (await timed_events(db_session, entry_id))[-2:] == [
            ("module_submitted", admin_id, None, minutes(10)),
            ("auto_submitted", admin_id, "The mock closed", minutes(10)),
        ]
        paper = await get_paper(client, user_token, test_id)
        assert (paper["phase"], paper["step"]) == ("finished", 1)

    async def test_close_in_the_grace_marks_at_the_deadline(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        admin_token,
        test_user,
        user_token,
        frozen,
    ):
        test_id, attempt_id, _ = await sat_down(
            client, db_session, admin_token, test_user.id, user_token
        )
        slots = await slot_modules(db_session, test_id)
        frozen.set(T0 + minutes(32, seconds=3))

        assert (await close(client, admin_token, test_id)).json()["handed_in"] == 1

        assert await marked(db_session, attempt_id) == [(slots[0], minutes(32), True)]
        attempt = await fresh(db_session, TestAttempt, attempt_id)
        assert utc(attempt.completed_at) == T0 + minutes(32)

    async def test_close_on_the_break_finishes_at_now_with_no_new_row(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        test_admin,
        admin_token,
        test_user,
        user_token,
        frozen,
    ):
        admin_id = test_admin.id
        test_id, attempt_id, entry_id = await sat_down(
            client, db_session, admin_token, test_user.id, user_token
        )
        slots = await slot_modules(db_session, test_id)
        # No read in between: the close itself walks the clock to the break
        frozen.set(T0 + minutes(66))

        assert (await close(client, admin_token, test_id)).json()["handed_in"] == 1

        assert await marked(db_session, attempt_id) == [
            (slots[0], minutes(32), True),
            (slots[1], minutes(64), True),
        ]
        attempt = await fresh(db_session, TestAttempt, attempt_id)
        assert attempt.status == AttemptStatus.COMPLETED
        assert attempt.is_auto_submitted is True
        assert utc(attempt.completed_at) == T0 + minutes(66)
        assert attempt.current_module_id is None and attempt.on_break_until is None
        assert attempt.math_scaled_score is None
        assert (await timed_events(db_session, entry_id))[-4:] == [
            ("module_submitted", None, None, minutes(32)),
            ("module_submitted", None, None, minutes(64)),
            ("break_started", None, None, minutes(64)),
            ("auto_submitted", admin_id, "The mock closed", minutes(66)),
        ]


# === 11. The staff queue during the sitting ===


class TestQueueDuringTheSitting:
    async def test_the_queue_stores_its_walk_before_it_answers(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        admin_token,
        test_user,
        user_token,
        frozen,
    ):
        test_id, attempt_id, _ = await sat_down(
            client, db_session, admin_token, test_user.id, user_token
        )
        slots = await slot_modules(db_session, test_id)
        frozen.set(T0 + minutes(40))

        response = await get_queue(client, admin_token, test_id)

        assert response.status_code == 200, response.text
        [row] = response.json()["rows"]
        # The walk opened Reading and Writing Module 2, which runs from 32 to 64
        assert row["remaining_seconds"] == 24 * 60
        # get_db commits only after the answer is sent, and here it never commits: what
        # staff were shown was stored by the route itself, so a rollback keeps it
        await db_session.rollback()
        assert await marked(db_session, attempt_id) == [(slots[0], minutes(32), True)]
        attempt = await fresh(db_session, TestAttempt, attempt_id)
        assert utc(attempt.module_deadline_at) == T0 + minutes(64)
