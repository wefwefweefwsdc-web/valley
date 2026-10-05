"""The steps of a test attempt that more than one path takes (mock-test-prompt.md R16, R20).

A student's own start and hand-in (endpoints/attempts.py) and the mock queue, which
starts a sitting from an entry and hands everyone in when a mock closes, open, mark
and finish attempts with this same code, so a closed sitting is marked exactly as a
handed-in one. Nothing here commits; the caller owns the transaction.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import wallclock
from app.models import AttemptAnswer, ModuleResult, Question, Test, TestAttempt, TestModule, User
from app.models.enums import AttemptStatus, SATModule, SATSection
from app.schemas.test import SubmitAnswerRequest
from app.services import marking, routing, scoring
from app.services.score_report_service import is_mock_sitting
from app.services.student_profile_service import profile_completed

ALREADY_SAT_DETAIL = "You have already sat this mock test."
PROFILE_INCOMPLETE = {
    "code": "profile_incomplete",
    "message": "Complete your profile before starting a test.",
}

SCOPE_SECTIONS = {
    "rw_only": (SATSection.READING_WRITING,),
    "math_only": (SATSection.MATH,),
}

_ANSWER_LENGTH = 255  # AttemptAnswer.answer
_SECTION_ORDER = {"reading_writing": 0, "math": 1}


async def require_profile(db: AsyncSession, user: User) -> None:
    """Students complete their profile before their first test or mock entry."""
    if not await profile_completed(db, user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=dict(PROFILE_INCOMPLETE))


async def settle_mock_start(db: AsyncSession, user: User, test: Test) -> TestAttempt | None:
    """Before a student starts a mock: the sitting to resume, or None to start one.

    One sitting per student, since a second run would score someone who has seen the
    paper. Starts are serialised per student (a row lock on Postgres), so two racing
    requests can't both create a sitting. Runs of the test from before it became a mock
    (scoped, or at extended time) are abandoned rather than carried into the sitting.
    """
    await db.execute(select(User.id).where(User.id == user.id).with_for_update())
    in_progress = (
        (
            await db.execute(
                select(TestAttempt)
                .where(
                    TestAttempt.user_id == user.id,
                    TestAttempt.test_id == test.id,
                    TestAttempt.status == AttemptStatus.IN_PROGRESS,
                )
                .order_by(TestAttempt.started_at.desc(), TestAttempt.id.desc())
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    already_sat = await db.scalar(
        select(func.count())
        .select_from(TestAttempt)
        .where(
            TestAttempt.user_id == user.id,
            TestAttempt.test_id == test.id,
            TestAttempt.status == AttemptStatus.COMPLETED,
        )
    )
    resume = None
    if not already_sat:
        resume = next((a for a in in_progress if is_mock_sitting(a.domain_breakdown)), None)
    now = wallclock.now()
    stale = [a for a in in_progress if a is not resume]
    for attempt in stale:
        attempt.status = AttemptStatus.ABANDONED
        attempt.completed_at = now
    if already_sat:
        if stale:
            # Keep the clean-up: the 409 below would otherwise roll it back
            await db.commit()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=ALREADY_SAT_DETAIL)
    return resume


async def open_attempt(
    db: AsyncSession,
    test: Test,
    user_id: int,
    modules: Sequence[TestModule],
    *,
    scope: str = "full",
    time_multiplier: float = 1.0,
    selected_module_id: int | None = None,
) -> TestAttempt:
    """Create an attempt on the first module of its route.

    `modules` are the ones in scope. The route decides where a sitting starts, as it
    decides every later module: a Module 1 before its Module 2s, whatever order the
    modules were saved in.
    """
    sorted_modules = sorted(
        modules, key=lambda m: (_SECTION_ORDER.get(m.section.value, 99), m.order_index)
    )
    first_module: TestModule | None
    if scope == "single_module":
        first_module = sorted_modules[0] if sorted_modules else None
    else:
        first_module = routing.next_module(
            sorted_modules, {}, SCOPE_SECTIONS.get(scope, routing.SECTION_ORDER)
        )
    if first_module is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No modules available for the selected scope",
        )

    attempt = TestAttempt(
        user_id=user_id,
        test_id=test.id,
        current_module_id=first_module.id,
        started_at=wallclock.now(),
    )
    # The config lives in the domain_breakdown JSON field as metadata
    attempt.domain_breakdown = {
        "_config": {
            "time_multiplier": time_multiplier,
            "scope": scope,
            "selected_module_id": selected_module_id,
            "filtered_module_ids": [m.id for m in sorted_modules],
            # Only a sitting of the test while it was a mock can earn a score report
            "mock": test.is_mock,
        }
    }
    db.add(attempt)
    await db.flush()
    return attempt


async def module_results(db: AsyncSession, attempt_id: int) -> list[ModuleResult]:
    result = await db.execute(
        select(ModuleResult).where(ModuleResult.attempt_id == attempt_id).order_by(ModuleResult.id)
    )
    return list(result.scalars().all())


def tally(row: ModuleResult) -> tuple[int, int]:
    """(correct, scorable) of a marked module. Rows marked before the scorable count
    existed count every question."""
    scorable = row.scorable_count if row.scorable_count is not None else row.total_count
    return row.correct_count, scorable


def stored_answer(answer: str | None) -> str | None:
    return answer[:_ANSWER_LENGTH] if answer else answer


def sheet_answers(sheet: dict[str, str] | None, module: TestModule) -> list[SubmitAnswerRequest]:
    """The autosaved answers (keyed by question id) that belong to this module."""
    if not sheet:
        return []
    ids = {str(q.id): q.id for q in module.questions}
    return [
        SubmitAnswerRequest(question_id=ids[key], answer=value)
        for key, value in sheet.items()
        if key in ids and isinstance(value, str)
    ]


@dataclass
class MarkedModule:
    result: ModuleResult
    # (question, answer, is_correct) of each answered question, for a practice response
    marked: list[tuple[Question, str | None, bool | None]]
    answered_ids: list[int]
    correct_ids: list[int]


def mark_module(
    db: AsyncSession,
    attempt: TestAttempt,
    module: TestModule,
    answers: Iterable[SubmitAnswerRequest],
    *,
    time_spent_seconds: int | None,
    at: datetime,
    auto: bool = False,
) -> MarkedModule:
    """Mark one module and add its answer rows and its ModuleResult to the session.

    `module` needs its questions loaded and `attempt.test` its modules.
    """
    question_map = {q.id: q for q in module.questions}
    # One answer per question: a repeated entry must not count twice
    given = {a.question_id: a for a in answers if a.question_id in question_map}

    correct_count = answered_count = scorable_count = 0
    marked: list[tuple[Question, str | None, bool | None]] = []
    answered_ids: list[int] = []
    correct_ids: list[int] = []
    for question in module.questions:
        scorable = marking.is_scorable(question.correct_answer)
        if scorable:
            scorable_count += 1
        else:
            marking.warn_if_keyless(question.id, question.correct_answer)
        answer_data = given.get(question.id)
        if answer_data is None:
            continue
        # A question with no key is never marked, right or wrong
        is_correct = (
            marking.is_correct(answer_data.answer, question.correct_answer) if scorable else None
        )
        if marking.is_answered(answer_data.answer):
            answered_ids.append(question.id)
            if scorable:
                answered_count += 1
        if is_correct:
            correct_ids.append(question.id)
            correct_count += 1
        marked.append((question, answer_data.answer, is_correct))
        db.add(
            AttemptAnswer(
                attempt_id=attempt.id,
                question_id=question.id,
                # Marked on the whole answer; stored cut to the column, so an overlong
                # paste can never make the hand-in itself fail
                answer=stored_answer(answer_data.answer),
                is_correct=is_correct,
                time_spent_seconds=answer_data.time_spent_seconds,
                is_flagged=answer_data.is_flagged,
            )
        )

    module_result = ModuleResult(
        attempt_id=attempt.id,
        module_id=module.id,
        correct_count=correct_count,
        total_count=len(module.questions),
        scorable_count=scorable_count,
        answered_count=answered_count,
        time_spent_seconds=time_spent_seconds,
        completed_at=at,
        is_auto_submitted=auto,
    )
    if module.module == SATModule.MODULE_1:
        _, module_2s = routing.split_section(attempt.test.modules, module.section)
        module_result.next_module_difficulty = routing.earned_difficulty(
            correct_count, scorable_count, [m.difficulty for m in module_2s]
        )
    db.add(module_result)
    return MarkedModule(module_result, marked, answered_ids, correct_ids)


def finish_attempt(
    attempt: TestAttempt,
    rows: list[ModuleResult],
    tallies: dict[int, tuple[int, int]],
    now: datetime,
) -> None:
    """Complete the attempt and freeze its counts and scores. A section with no marked
    module ends with no scaled score."""
    attempt.status = AttemptStatus.COMPLETED
    attempt.completed_at = now
    attempt.current_module_id = None
    attempt.answered_count = sum(r.answered_count or 0 for r in rows)
    attempt.correct_count = sum(r.correct_count for r in rows)
    attempt.time_taken_seconds = sum(r.time_spent_seconds or 0 for r in rows)

    modules = attempt.test.modules
    mock = is_mock_sitting(attempt.domain_breakdown)
    scores: dict[SATSection, int | None] = {}
    for section in routing.SECTION_ORDER:
        sat = scoring.section_tally([m for m in modules if m.section == section], tallies)
        raw = sat[0] if sat else None
        if section == SATSection.READING_WRITING:
            attempt.reading_writing_raw_score = raw
        else:
            attempt.math_raw_score = raw
        scores[section] = scoring.section_score(modules, section, tallies, default_bands=mock)
    attempt.reading_writing_scaled_score = scores[SATSection.READING_WRITING]
    attempt.math_scaled_score = scores[SATSection.MATH]
    if mock:
        attempt.total_score = scoring.mock_total(scores.values())
    else:
        attempt.total_score = scoring.practice_total(
            attempt.reading_writing_scaled_score, attempt.math_scaled_score
        )
