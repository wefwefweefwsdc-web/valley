"""The student's side of a mock sitting: join with the code, wait, start (mock-test-prompt.md
R16), then sit the paper (R17, R18, R21, R22).

No route takes an entry id: the entry is always the current student's own entry in the
paper, so one student can never read or move another's. The paper routes never serve a
question id either: they speak in positions, 1..N across the sitting.
"""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import flag_modified

from app.core import wallclock
from app.core.codes import normalise_code
from app.core.database import get_db
from app.core.deps import ActiveUser
from app.models import MockEntry, Question, Test, TestAttempt, TestModule, User
from app.models.enums import QuestionType, SATModule, SATSection
from app.models.mock import MockEntryStatus
from app.schemas.mock_queue import JoinRequest, MockEntryState
from app.schemas.mock_sitting import (
    MockModuleInfo,
    MockPaper,
    MockSave,
    MockSaveResponse,
    StudentFigure,
    StudentOption,
    StudentPassage,
    StudentQuestion,
)
from app.services import attempt_flow, mock_queue, paper_edit, paper_import, sitting, sitting_db
from app.services.analytics_service import AnalyticsService
from app.services.codes import resolve_code
from app.services.mock_events import utc_or_none
from app.services.mock_gate import MOCK_OPEN, review_opens_on_submit
from app.services.routing import SECTION_ORDER
from app.services.sitting_db import Sitting

router = APIRouter(prefix="/mock", tags=["Mock sitting"])
logger = logging.getLogger(__name__)

NOT_STARTED = "Start the paper from the lobby first."
HANDED_IN = "This paper is already handed in."
TIME_UP = "Time is up for this module."
# Why a save is refused in each phase but a module's
_NO_SAVE = {
    "not_started": ("not_started", NOT_STARTED),
    "finished": ("finished", HANDED_IN),
    "break": ("on_break", "Saving is off during the break."),
}


def _no_open_mock() -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=mock_queue.NO_OPEN_MOCK)


def _refused(code: str, message: str) -> HTTPException:
    """A paper route's 409: the page acts on `code`."""
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT, detail={"code": code, "message": message}
    )


async def _paper(db: AsyncSession, test_id: int) -> Test:
    test = (
        await db.execute(
            select(Test)
            .where(Test.id == test_id)
            .options(selectinload(Test.modules))
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if test is None or not test.is_mock:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Test not found")
    return test


@router.post("/join", response_model=MockEntryState)
async def join_mock(
    data: JoinRequest,
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> MockEntryState:
    """Join an open mock with its code. Joining again returns the same entry.

    Every miss (an unknown code, a poll's code, a draft or closed mock) gets the same
    answer, so the endpoint never confirms that a code exists.
    """
    await attempt_flow.require_profile(db, current_user)
    found = await resolve_code(db, normalise_code(data.code))
    if found is None or found[0] != "mock":
        raise _no_open_mock()
    # Wait out a close in flight, then join only if the paper is still open
    test = await mock_queue.lock_paper(db, found[1].id, share=True)
    if test is None or not test.is_mock or test.mock_status != MOCK_OPEN:
        raise _no_open_mock()
    entry = await mock_queue.join(db, test, current_user)
    mock_queue.touch(entry)
    await db.commit()
    return await mock_queue.entry_state(db, test, entry)


@router.get("/{test_id}/me", response_model=MockEntryState)
async def my_entry(
    test_id: int,
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> MockEntryState:
    """The lobby: where the current student's entry stands."""
    test = await _paper(db, test_id)
    entry = await mock_queue.find_entry(db, test.id, current_user.id)
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No entry")
    await mock_queue.settle(db, entry, test)
    mock_queue.touch(entry)
    # Settling writes: it is durable before the student hears of it
    await db.commit()
    return await mock_queue.entry_state(db, test, entry)


@router.post("/{test_id}/start", response_model=MockEntryState)
async def start_sitting(
    test_id: int,
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> MockEntryState:
    """Begin the sitting once staff let the entry in. Starting again returns it."""
    # Wait out a close in flight: the start either lands before it, and is handed in
    # by it, or sees the paper closed
    test = await mock_queue.lock_paper(db, test_id, share=True)
    if test is None or not test.is_mock:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Test not found")
    entry, _ = await mock_queue.start(db, test, current_user)
    mock_queue.touch(entry)
    await db.commit()
    return await mock_queue.entry_state(db, test, entry)


@router.post("/{test_id}/fullscreen-exit", status_code=status.HTTP_204_NO_CONTENT)
async def record_fullscreen_exit(
    test_id: int,
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> Response:
    """Fire and forget: counted only while the student is writing."""
    await mock_queue.fullscreen_exit(db, test_id, current_user)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# === The paper ===


async def _live(
    db: AsyncSession, test_id: int, user: User
) -> tuple[Test, MockEntry, Sitting | None]:
    """The paper (locked FOR SHARE, so a close in flight goes first), the student's entry,
    and the sitting walked to now: None unless it is under way.

    Every caller commits before it answers, 409s included: what the clock walked stays.
    """
    test = await mock_queue.lock_paper(db, test_id, share=True)
    if test is None or not test.is_mock:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Test not found")
    entry = await mock_queue.find_entry(db, test.id, user.id)
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Join the mock first.")
    s = None
    if entry.status == mock_queue.IN_PROGRESS and entry.attempt_id is not None:
        s = await sitting_db.load_sitting(db, test, entry)
        sitting.settle(s.clock, s.route, wallclock.now())
        # No actor: the deadlines the clock passed are nobody's doing
        await sitting_db.write_back(db, s)
        await db.refresh(entry)
    else:
        await mock_queue.settle(db, entry, test)
    mock_queue.touch(entry)
    return test, entry, s


def _phase(entry: MockEntry, s: Sitting | None) -> sitting.Phase:
    if s is not None:
        return sitting.phase(s.clock)
    return "finished" if entry.status == mock_queue.SUBMITTED else "not_started"


def _placed(s: Sitting) -> tuple[TestModule, list[tuple[int, Question]]]:
    """The open module and its questions with their positions (D-a): numbered by
    question_number, on from the questions of the modules already marked."""
    assert s.clock.module_id is not None
    module = s.modules[s.clock.module_id]
    first = 1 + sum(len(s.modules[r.module_id].questions) for r in s.rows)
    in_order = sorted(module.questions, key=lambda q: (q.question_number, q.id))
    return module, [(first + i, q) for i, q in enumerate(in_order)]


def _label(test: Test, module: TestModule) -> str:
    """As in "Section 1, Module 2: Reading and Writing". Sections count as the paper has
    them, so a Math-only paper's Math is Section 1."""
    sections = [
        section for section in SECTION_ORDER if any(m.section == section for m in test.modules)
    ]
    number = 1 if module.module == SATModule.MODULE_1 else 2
    name = paper_import.SECTION_LABELS[module.section]
    return f"Section {sections.index(module.section) + 1}, Module {number}: {name}"


def _picture(url: object) -> str | None:
    """A stored picture as the page loads it: one of ours by its figure token alone."""
    if not isinstance(url, str) or not url:
        return None
    key = paper_edit.figure_key(url)
    return paper_edit.figure_url(key) if key else url


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _student_question(position: int, number: int, q: Question) -> StudentQuestion:
    """Field by field, so nothing else of the question or its passage reaches the page."""
    options = None
    if q.question_type != QuestionType.STUDENT_PRODUCED_RESPONSE and q.options:
        options = [
            StudentOption(
                id=str(o.get("id", "")),
                text=_text(o.get("text")) or "",
                image_url=_picture(o.get("image_url")),
            )
            for o in q.options
            if isinstance(o, dict)
        ]
    passage = None
    if q.passage is not None:
        figures = []
        for figure in q.passage.figures or []:
            url = _picture(figure.get("url")) if isinstance(figure, dict) else None
            if url is not None:
                figures.append(
                    StudentFigure(
                        url=url, alt=_text(figure.get("alt")), caption=_text(figure.get("caption"))
                    )
                )
        passage = StudentPassage(title=q.passage.title, content=q.passage.content, figures=figures)
    return StudentQuestion(
        position=position,
        number=number,
        type=q.question_type,
        text=q.question_text,
        image_url=_picture(q.question_image_url),
        image_alt=q.question_image_alt,
        options=options,
        passage=passage,
    )


def _module_info(
    test: Test, s: Sitting, module: TestModule, placed: list[tuple[int, Question]]
) -> MockModuleInfo:
    length = sitting.module_length(s.clock, module.time_limit_minutes)
    return MockModuleInfo(
        section=module.section.value,
        number=1 if module.module == SATModule.MODULE_1 else 2,
        label=_label(test, module),
        # Rounded up to the minute
        minutes=-(-int(length.total_seconds()) // 60),
        question_count=len(placed),
        first_position=placed[0][0] if placed else 1,
        calculator=module.section == SATSection.MATH and bool(test.calculator_allowed),
        has_grid_in=any(
            q.question_type == QuestionType.STUDENT_PRODUCED_RESPONSE for _, q in placed
        ),
    )


async def _paper_state(
    db: AsyncSession, test: Test, entry: MockEntry, s: Sitting | None, user: User
) -> MockPaper:
    """The exam page as the sitting stands. Built after the commit."""
    now = wallclock.now()
    phase = _phase(entry, s)
    module_count, _ = mock_queue._module_count(test)
    attempt: TestAttempt | None = None
    if s is not None:
        attempt = s.attempt
    elif entry.attempt_id is not None:
        attempt = await db.get(TestAttempt, entry.attempt_id, populate_existing=True)

    if s is not None:
        step = len(s.rows)
        remaining = sitting.remaining_seconds(s.clock, now)
        deadline_at = s.clock.deadline_at
    elif phase == "finished" and attempt is not None:
        step = len(await attempt_flow.module_results(db, attempt.id))
        remaining = 0
        deadline_at = utc_or_none(attempt.deadline_at)
    else:
        # Not started: the whole paper
        minutes = sitting.paper_minutes(test.modules, paper_import.effective_break(test))
        step, remaining, deadline_at = 0, (minutes + entry.extension_minutes) * 60, None

    paper = MockPaper(
        status=MockEntryStatus(entry.status).value,
        phase=phase,
        server_now=now,
        remaining_seconds=remaining,
        deadline_at=deadline_at,
        module_deadline_at=s.clock.module_deadline_at if s and phase == "module" else None,
        on_break_until=s.clock.on_break_until if s and phase == "break" else None,
        step=step,
        module_count=module_count,
        display_id=entry.display_id,
        student_name=user.full_name or "",
        review_on_submit=review_opens_on_submit(test),
    )
    if s is not None and phase == "module":
        module, placed = _placed(s)
        sheet = s.attempt.answer_sheet or {}
        paper.module = _module_info(test, s, module, placed)
        paper.questions = [
            _student_question(position, number, q)
            for number, (position, q) in enumerate(placed, start=1)
        ]
        paper.answers = {
            str(position): sheet[str(q.id)]
            for position, q in placed
            if isinstance(sheet.get(str(q.id)), str)
        }
    elif s is not None and phase == "break":
        following = s.route.next_module()
        paper.next_label = _label(test, s.modules[following]) if following is not None else None
    elif phase == "finished" and attempt is not None:
        # D3: the score is shown at hand-in; the rest waits for the review
        paper.total_score = attempt.total_score
        paper.reading_writing_score = attempt.reading_writing_scaled_score
        paper.math_score = attempt.math_scaled_score
        paper.attempt_id = attempt.id
    return paper


async def _refresh_analytics(db: AsyncSession, user_id: int) -> None:
    """Best effort once the finish has committed, as the hand-in of a practice test does:
    a clash with another request creating the same analytics row is dropped."""
    try:
        async with db.begin_nested():
            await AnalyticsService(db).update_student_analytics(user_id)
    except IntegrityError:
        logger.warning("Student analytics for user %s not refreshed after a clash", user_id)


@router.get("/{test_id}/paper", response_model=MockPaper)
async def get_paper(
    test_id: int,
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> MockPaper:
    """The exam page: the open module, the break, or the finish. Reading it walks the
    clock, so a module whose time ran out is handed in here."""
    test, entry, s = await _live(db, test_id, current_user)
    await db.commit()
    return await _paper_state(db, test, entry, s, current_user)


@router.put("/{test_id}/answers", response_model=MockSaveResponse)
async def save_answers(
    test_id: int,
    data: MockSave,
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> MockSaveResponse:
    """Autosave (R22): the open module's answers replace the ones the server holds for it.
    A save meant for a module that has closed is refused, never put in the next one."""
    test, entry, s = await _live(db, test_id, current_user)
    now = wallclock.now()
    phase = _phase(entry, s)
    if s is None or phase != "module":
        await db.commit()
        raise _refused(*_NO_SAVE[phase])
    if data.step != len(s.rows) or not sitting.can_save(s.clock, now):
        await db.commit()
        raise _refused("time_up", TIME_UP)

    module, placed = _placed(s)
    by_position = {position: q.id for position, q in placed}
    by_qid: dict[str, str] = {}
    for key, value in data.answers.items():
        question_id = by_position.get(int(key))
        # Another module's position is dropped
        if question_id is not None:
            by_qid[str(question_id)] = value
    s.attempt.answer_sheet = sitting.merge_answers(
        s.attempt.answer_sheet, by_qid, [q.id for q in module.questions]
    )
    flag_modified(s.attempt, "answer_sheet")
    await db.commit()
    return MockSaveResponse(
        saved_at=now, remaining_seconds=sitting.remaining_seconds(s.clock, now), server_time=now
    )


@router.post("/{test_id}/submit", response_model=MockPaper)
async def submit_module(
    test_id: int,
    step: Annotated[int, Query(ge=0)],
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> MockPaper:
    """Hand in the open module (R22). `step` is the paper's step when the page opened
    the module: a repeat or a late click (a timer and a click at once) answers with the
    sitting as it stands and does nothing, so it never hands in the next module empty."""
    test, entry, s = await _live(db, test_id, current_user)
    phase = _phase(entry, s)
    if phase == "not_started":
        await db.commit()
        raise _refused("not_started", NOT_STARTED)
    finished = False
    if s is not None and phase != "finished" and step == len(s.rows):
        if phase == "break":
            await db.commit()
            raise _refused("on_break", "The break is on. Resume testing to open the next module.")
        assert s.clock.module_id is not None
        try:
            sitting.hand_in(s.clock, s.route, wallclock.now(), s.clock.module_id)
        except sitting.ClockError as exc:
            await db.commit()
            raise _refused("time_up", str(exc)) from None
        await sitting_db.write_back(db, s, actor_id=current_user.id)
        # Again: the finish re-reads the entry
        mock_queue.touch(entry)
        finished = s.clock.finished
    # The hand-in is durable before the student hears of it
    await db.commit()
    if finished:
        await _refresh_analytics(db, current_user.id)
    return await _paper_state(db, test, entry, s, current_user)


@router.post("/{test_id}/end-break", response_model=MockPaper)
async def end_break(
    test_id: int,
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> MockPaper:
    """Resume testing (R18): the next module opens now. It only shortens the break; at
    any other time it does nothing."""
    test, entry, s = await _live(db, test_id, current_user)
    phase = _phase(entry, s)
    if phase == "not_started":
        await db.commit()
        raise _refused("not_started", NOT_STARTED)
    if s is not None and phase == "break":
        sitting.end_break(s.clock, s.route, wallclock.now())
        await sitting_db.write_back(db, s, actor_id=current_user.id)
        mock_queue.touch(entry)
    await db.commit()
    return await _paper_state(db, test, entry, s, current_user)
