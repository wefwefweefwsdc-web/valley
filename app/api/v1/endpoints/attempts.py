import logging
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core import wallclock
from app.core.codes import normalise_code
from app.core.database import get_db
from app.core.deps import ActiveUser
from app.models import (
    MockEntryStatus,
    ModuleResult,
    Question,
    Test,
    TestAttempt,
    TestModule,
    User,
)
from app.models.enums import AttemptStatus
from app.schemas import (
    AttemptListResponse,
    DomainBreakdown,
    SubmitModuleRequest,
    TestAttemptDetailResponse,
    TestAttemptResponse,
    TestModuleWithQuestions,
)
from app.schemas.test import ModuleResultResponse, QuestionReviewView, QuestionStudentView
from app.services import attempt_flow, marking, mock_queue, routing
from app.services.analytics_service import AnalyticsService
from app.services.email_service import send_score_report_html_email
from app.services.mock_gate import (
    RESULTS_HELD_DETAIL,
    cohort_held,
    is_student_view_of_mock,
    results_held,
)
from app.services.question_stats import count_answers
from app.services.score_report_service import build_score_report, is_mock_sitting

# === Request/Response schemas for new endpoints ===

class TestConfigRequest(BaseModel):
    """Configuration options when starting a test."""
    time_multiplier: float = 1.0  # 1, 1.5, or 2
    scope: str = "full"  # full, rw_only, math_only, single_module
    selected_module_id: int | None = None


class StartTestWithConfigRequest(BaseModel):
    """Request body for starting a test with configuration."""
    test_id: int
    config: TestConfigRequest | None = None
    access_code: str | None = None  # required for mock tests


class ModuleReviewResponse(BaseModel):
    """A module with its questions for review."""
    module_id: int
    section: str
    module_type: str
    difficulty: str | None = None  # None for mocks
    questions: list[QuestionReviewView]


class AttemptReviewResponse(BaseModel):
    """Full review response with all questions and answers."""
    attempt_id: int
    test_id: int
    test_title: str
    status: str
    started_at: datetime
    completed_at: datetime | None
    total_score: int | None
    reading_writing_scaled_score: int | None
    math_scaled_score: int | None
    modules: list[ModuleReviewResponse]
    summary: dict

router = APIRouter(prefix="/attempts", tags=["Test Attempts"])
logger = logging.getLogger(__name__)


def _attempt_response(attempt: TestAttempt, test: Test) -> TestAttemptResponse:
    return TestAttemptResponse(
        id=attempt.id,
        test_id=attempt.test_id,
        test_title=test.title,
        status=attempt.status,
        started_at=attempt.started_at,
        completed_at=attempt.completed_at,
        current_module_id=attempt.current_module_id,
        current_question_number=attempt.current_question_number,
        is_mock=test.is_mock,
    )


def _use_mock_paper(attempt: TestAttempt) -> HTTPException:
    """A student sits a mock on its own paper page (/mock/{test_id}/paper), which walks
    the clock and never serves a question id."""
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={"code": "use_mock_paper", "test_id": attempt.test_id},
    )


@router.post("", response_model=TestAttemptResponse, status_code=status.HTTP_201_CREATED)
async def start_test(
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    test_id: int | None = None,
    access_code: str | None = None,
    request_body: StartTestWithConfigRequest | None = None,
):
    """
    Start a new test attempt with optional configuration.

    Supports both query param (test_id) for backwards compatibility
    and request body for full configuration.

    Config options:
    - time_multiplier: 1, 1.5, or 2 (for extended time)
    - scope: full, rw_only, math_only, single_module
    - selected_module_id: Required if scope is single_module

    Students must complete their profile first, and mock tests additionally need
    their active access code (admins excepted); an attempt already in progress
    can always be resumed.
    """
    # Get test_id from either query param or body
    actual_test_id = test_id
    config = None

    if request_body:
        actual_test_id = request_body.test_id
        config = request_body.config
        access_code = request_body.access_code or access_code

    if not actual_test_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="test_id is required (either as query param or in request body)"
        )

    # Verify test exists and is published
    result = await db.execute(
        select(Test)
        .options(selectinload(Test.modules))
        .where(Test.id == actual_test_id, Test.is_published == True)  # noqa: E712
    )
    test = result.scalar_one_or_none()

    if not test:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Test not found")

    # A mock is always the full paper at standard time: a student can't pick a
    # section or give themselves 2x time.
    sitting_mock = is_student_view_of_mock(test, current_user)
    if sitting_mock:
        config = None
        # Wait out an import, module delete or close in flight, then start on the shape
        # it left
        test = (
            await db.execute(
                select(Test)
                .options(selectinload(Test.modules))
                .where(Test.id == test.id)
                .with_for_update(read=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        existing_sitting = await attempt_flow.settle_mock_start(db, current_user, test)
        if existing_sitting:
            return _attempt_response(existing_sitting, test)

    # Check for existing in-progress attempt (only for same test with no config)
    if not sitting_mock and (not config or config.scope.lower() == "full"):
        result = await db.execute(
            select(TestAttempt)
            .where(
                TestAttempt.user_id == current_user.id,
                TestAttempt.test_id == actual_test_id,
                TestAttempt.status == AttemptStatus.IN_PROGRESS,
            )
            .order_by(TestAttempt.started_at.desc(), TestAttempt.id.desc())
        )
        # first(): two racing starts can leave two in progress; resume the newest
        existing = result.scalars().first()

        if existing:
            # Return existing attempt instead of creating new one
            return _attempt_response(existing, test)

    if sitting_mock:
        # A wrong or missing code gets the same answer as a test that does not exist,
        # so probing ids never confirms that a mock exists
        if not test.mock_code or normalise_code(access_code or "") != test.mock_code:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Test not found")
        if test.mock_status != "active":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This mock test is not open right now.",
            )

    await attempt_flow.require_profile(db, current_user)

    if sitting_mock:
        # A mock sitting starts only through its entry: the queue decides who is let in
        entry = await mock_queue.find_entry(db, test.id, current_user.id)
        if entry is None or entry.status not in (
            MockEntryStatus.APPROVED,
            MockEntryStatus.IN_PROGRESS,
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail=mock_queue.JOIN_FIRST
            )
        entry, attempt = await mock_queue.start(db, test, current_user)
        mock_queue.touch(entry)
        # The sitting exists before the student hears of it
        await db.commit()
        return _attempt_response(attempt, test)

    # Filter modules based on config scope
    available_modules = test.modules
    scope = config.scope.lower() if config else "full"
    if config:
        if scope == "rw_only":
            available_modules = [m for m in test.modules if m.section.value == "reading_writing"]
        elif scope == "math_only":
            available_modules = [m for m in test.modules if m.section.value == "math"]
        elif scope == "single_module" and config.selected_module_id:
            available_modules = [m for m in test.modules if m.id == config.selected_module_id]
            if not available_modules:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Selected module not found in this test"
                )

    if not available_modules:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No modules available for the selected scope"
        )

    attempt = await attempt_flow.open_attempt(
        db,
        test,
        current_user.id,
        available_modules,
        scope=scope,
        time_multiplier=config.time_multiplier if config else 1.0,
        selected_module_id=config.selected_module_id if config else None,
    )
    return _attempt_response(attempt, test)


@router.get("", response_model=AttemptListResponse)
async def list_my_attempts(
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    status_filter: AttemptStatus | None = None,
):
    """List current user's test attempts."""
    query = select(TestAttempt).where(TestAttempt.user_id == current_user.id)

    if status_filter:
        query = query.where(TestAttempt.status == status_filter)

    count_query = select(func.count()).select_from(query.subquery())
    total = (await db.execute(count_query)).scalar() or 0

    query = query.offset((page - 1) * page_size).limit(page_size)
    query = query.order_by(TestAttempt.started_at.desc())
    query = query.options(
        selectinload(TestAttempt.test),
        selectinload(TestAttempt.module_results)
    )

    result = await db.execute(query)
    attempts = result.scalars().all()

    items = []
    for a in attempts:
        # Calculate total time spent across all modules
        total_time = sum(
            (mr.time_spent_seconds or 0) for mr in a.module_results
        )

        # Extract scope from metadata
        scope = (a.domain_breakdown or {}).get("_config", {}).get("scope", "full")

        items.append(TestAttemptResponse(
            id=a.id,
            test_id=a.test_id,
            test_title=a.test.title,
            status=a.status,
            started_at=a.started_at,
            completed_at=a.completed_at,
            current_module_id=a.current_module_id,
            current_question_number=a.current_question_number,
            total_score=a.total_score,
            time_spent_seconds=total_time,
            scope=scope,
            is_mock=a.test.is_mock,
        ))

    return AttemptListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=(total + page_size - 1) // page_size,
    )


@router.get("/{attempt_id}", response_model=TestAttemptDetailResponse)
async def get_attempt(
    attempt_id: int,
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Get attempt details with domain breakdown."""
    result = await db.execute(
        select(TestAttempt)
        .options(
            selectinload(TestAttempt.test).selectinload(Test.modules),
            selectinload(TestAttempt.module_results),
            selectinload(TestAttempt.answers),
        )
        .where(TestAttempt.id == attempt_id, TestAttempt.user_id == current_user.id)
    )
    attempt = result.scalar_one_or_none()

    if not attempt:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Attempt not found")

    # Until staff release the review, a mock shows the scaled score only (decision D3)
    held = results_held(
        attempt.test,
        current_user,
        finished=attempt.status in (AttemptStatus.COMPLETED, AttemptStatus.ABANDONED),
    )
    hide_cohort = held or cohort_held(attempt.test, current_user)

    # Calculate domain breakdown from answers
    domain_breakdown = []
    if attempt.status == AttemptStatus.COMPLETED and attempt.answers and not held:
        # Get all question IDs from this attempt
        question_ids = [a.question_id for a in attempt.answers]

        # Fetch questions with their domains
        questions_result = await db.execute(
            select(Question).where(Question.id.in_(question_ids))
        )
        questions = {q.id: q for q in questions_result.scalars().all()}

        # Group answers by domain
        domain_stats: dict[str, dict] = {}
        for answer in attempt.answers:
            question = questions.get(answer.question_id)
            # A question with no key counts nowhere, as in the score
            if question and question.domain and marking.is_scorable(question.correct_answer):
                domain_key = question.domain.value
                if domain_key not in domain_stats:
                    domain_stats[domain_key] = {"correct": 0, "total": 0}
                domain_stats[domain_key]["total"] += 1
                if answer.is_correct:
                    domain_stats[domain_key]["correct"] += 1

        # Convert to DomainBreakdown list
        from app.models.enums import QuestionDomain
        for domain_key, stats in domain_stats.items():
            try:
                domain_enum = QuestionDomain(domain_key)
                percentage = (stats["correct"] / stats["total"] * 100) if stats["total"] > 0 else 0
                domain_breakdown.append(DomainBreakdown(
                    domain=domain_enum,
                    correct=stats["correct"],
                    total=stats["total"],
                    percentage=round(percentage, 1)
                ))
            except ValueError:
                pass  # Skip invalid domain values

    # Build module results from the already-loaded test modules (any stray ones in one query)
    modules_by_id = {m.id: m for m in attempt.test.modules}
    missing_ids = {mr.module_id for mr in attempt.module_results} - modules_by_id.keys()
    if missing_ids:
        extra_modules = await db.execute(select(TestModule).where(TestModule.id.in_(missing_ids)))
        modules_by_id.update({m.id: m for m in extra_modules.scalars().all()})

    module_results_response = []
    for mr in attempt.module_results if not held else []:
        module = modules_by_id.get(mr.module_id)
        if module:
            # next_module_difficulty is left out: students are never told which module 2 they got
            module_results_response.append(ModuleResultResponse(
                module_id=mr.module_id,
                section=module.section,
                module_type=module.module,
                correct_count=mr.correct_count,
                total_count=attempt_flow.tally(mr)[1],
                time_spent_seconds=mr.time_spent_seconds,
            ))

    score_report = await build_score_report(db, attempt, current_user)
    if score_report and hide_cohort:
        score_report = score_report.model_copy(
            update={
                "total_percentile": None,
                "reading_writing_percentile": None,
                "math_percentile": None,
                "takers_count": 0,
            }
        )

    return TestAttemptDetailResponse(
        id=attempt.id,
        test_id=attempt.test_id,
        test_title=attempt.test.title,
        status=attempt.status,
        started_at=attempt.started_at,
        completed_at=attempt.completed_at,
        current_module_id=attempt.current_module_id,
        current_question_number=attempt.current_question_number,
        reading_writing_raw_score=None if held else attempt.reading_writing_raw_score,
        math_raw_score=None if held else attempt.math_raw_score,
        reading_writing_scaled_score=attempt.reading_writing_scaled_score,
        math_scaled_score=attempt.math_scaled_score,
        total_score=attempt.total_score,
        percentile=None if hide_cohort else attempt.percentile,
        domain_breakdown=domain_breakdown if domain_breakdown else None,
        module_results=module_results_response,
        scope=(attempt.domain_breakdown or {}).get("_config", {}).get("scope", "full"),
        is_mock=attempt.test.is_mock,
        test_type=attempt.test.test_type,
        score_report=score_report,
        review_available=(
            attempt.status in (AttemptStatus.COMPLETED, AttemptStatus.ABANDONED) and not held
        ),
    )


@router.get("/{attempt_id}/current-module", response_model=TestModuleWithQuestions)
async def get_current_module(
    attempt_id: int,
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Get the current module with questions for an in-progress attempt."""
    result = await db.execute(
        select(TestAttempt)
        .options(selectinload(TestAttempt.test))
        .where(TestAttempt.id == attempt_id, TestAttempt.user_id == current_user.id)
    )
    attempt = result.scalar_one_or_none()

    # A student's mock sitting, finished or not, lives on its paper page: an old /exam
    # link then lands on the mock lobby instead of a "not found" page
    if attempt and is_student_view_of_mock(attempt.test, current_user):
        raise _use_mock_paper(attempt)
    if not attempt or attempt.status != AttemptStatus.IN_PROGRESS:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Active attempt not found",
        )

    if not attempt.current_module_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No current module set",
        )

    # Get module with questions
    result = await db.execute(
        select(TestModule)
        .options(selectinload(TestModule.questions).selectinload(Question.passage))
        .where(TestModule.id == attempt.current_module_id)
    )
    module = result.scalar_one_or_none()

    if not module:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Module not found")

    # Convert questions to student view (no correct answers)
    questions = sorted(module.questions, key=lambda q: q.question_number)
    student_questions = [
        QuestionStudentView(
            id=q.id,
            question_number=q.question_number,
            question_text=q.question_text,
            question_type=q.question_type,
            question_image_url=q.question_image_url,
            question_image_alt=q.question_image_alt,
            options=q.options,
            answer_constraints=q.answer_constraints,
            passage=q.passage,
        )
        for q in questions
    ]

    # Get time multiplier from attempt config
    config_data = (attempt.domain_breakdown or {}).get("_config", {})
    time_multiplier = config_data.get("time_multiplier", 1.0)
    adjusted_time_limit = int(module.time_limit_minutes * time_multiplier)

    return TestModuleWithQuestions(
        id=module.id,
        test_id=module.test_id,
        section=module.section,
        module=module.module,
        difficulty=None,  # never shown while sitting: it would reveal the routing
        time_limit_minutes=adjusted_time_limit,
        order_index=module.order_index,
        created_at=module.created_at,
        updated_at=module.updated_at,
        question_count=len(questions),
        questions=student_questions,
    )


@router.post("/{attempt_id}/submit-module")
async def submit_module(
    attempt_id: int,
    data: SubmitModuleRequest,
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, Any]:
    """Hand in a module: mark it, then open the next module or finish the test.

    A repeat of a hand-in that was already marked (a double click, a retry after a lost
    response, two tabs) answers with the current state and never marks twice.
    """
    result = await db.execute(
        select(TestAttempt)
        .options(selectinload(TestAttempt.test).selectinload(Test.modules))
        .where(TestAttempt.id == attempt_id, TestAttempt.user_id == current_user.id)
    )
    attempt = result.scalar_one_or_none()
    if not attempt:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Active attempt not found"
        )
    if is_student_view_of_mock(attempt.test, current_user):
        raise _use_mock_paper(attempt)

    earlier = await attempt_flow.module_results(db, attempt.id)
    repeat = next((r for r in earlier if r.module_id == data.module_id), None)
    if repeat:
        # A concurrent duplicate can read the attempt just before the first hand-in
        # commits and its result just after: answer with the state that hand-in left
        await db.refresh(attempt, attribute_names=_HAND_IN_STATE)
        return _hand_in_state(attempt, repeat, current_user)

    if attempt.status != AttemptStatus.IN_PROGRESS:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Active attempt not found"
        )
    if data.module_id != attempt.current_module_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Module does not match current module",
        )

    module_query = await db.execute(
        select(TestModule)
        .options(selectinload(TestModule.questions))
        .where(TestModule.id == data.module_id)
    )
    module = module_query.scalar_one_or_none()
    if not module:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Module not found")

    # Claim the hand-in. Of two racing requests only one moves the attempt off this
    # module; on Postgres the other waits on the row lock, then matches nothing.
    claim = await db.execute(
        update(TestAttempt)
        .where(
            TestAttempt.id == attempt.id,
            TestAttempt.status == AttemptStatus.IN_PROGRESS,
            TestAttempt.current_module_id == data.module_id,
        )
        .values(current_module_id=None)
        .execution_options(synchronize_session=False)
    )
    if claim.rowcount == 0:  # type: ignore[attr-defined]
        await db.refresh(attempt, attribute_names=_HAND_IN_STATE)
        repeat = next(
            (
                r
                for r in await attempt_flow.module_results(db, attempt.id)
                if r.module_id == data.module_id
            ),
            None,
        )
        if repeat:
            return _hand_in_state(attempt, repeat, current_user)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="This module was already handed in."
        )

    now = wallclock.now()
    hand_in = attempt_flow.mark_module(
        db,
        attempt,
        module,
        data.answers,
        time_spent_seconds=data.time_spent_seconds,
        at=now,
    )
    module_result = hand_in.result
    marked = hand_in.marked
    modules = attempt.test.modules

    rows = [*earlier, module_result]
    tallies = {r.module_id: attempt_flow.tally(r) for r in rows}
    config = (attempt.domain_breakdown or {}).get("_config", {})
    scope = config.get("scope", "full")
    following = None
    if scope != "single_module":
        sections = attempt_flow.SCOPE_SECTIONS.get(scope, routing.SECTION_ORDER)
        following = routing.next_module(modules, tallies, sections)

    if following is not None:
        attempt.current_module_id = following.id
        attempt.current_question_number = 1
    else:
        attempt_flow.finish_attempt(attempt, rows, tallies, now)
        await AnalyticsService(db).record_score_history(attempt)
        if attempt.test.is_mock:
            # The sitting's entry is handed in with it
            await mock_queue.record_hand_in(db, attempt, current_user)
    await count_answers(db, hand_in.answered_ids, hand_in.correct_ids)

    # The hand-in is durable before the client hears of it: the request's own commit
    # runs only after the response is sent
    await db.commit()

    if following is None:
        await _refresh_student_analytics(db, current_user.id)

    # Mid-mock, the response carries no key, tally or domain: nothing that tells the
    # student how they did or which module 2 comes next.
    if is_student_view_of_mock(attempt.test, current_user):
        return _hand_in_state(attempt, module_result, current_user)

    domain_stats: dict[str, dict[str, int]] = {}
    question_results = []
    for question, answer, is_correct in marked:
        question_results.append({
            "id": question.id,
            "question_number": question.question_number,
            "is_correct": is_correct,
            "correct_answer": question.correct_answer,
            "user_answer": answer,
            "domain": question.domain.value if question.domain else None,
        })
        if question.domain and marking.is_scorable(question.correct_answer):
            stats = domain_stats.setdefault(question.domain.value, {"correct": 0, "total": 0})
            stats["total"] += 1
            stats["correct"] += int(bool(is_correct))
    domain_breakdown = [
        {
            "domain": domain,
            "correct": stats["correct"],
            "total": stats["total"],
            "accuracy": round(stats["correct"] / stats["total"] * 100, 1),
        }
        for domain, stats in domain_stats.items()
    ]

    return {
        **_hand_in_state(attempt, module_result, current_user),
        "domain_breakdown": domain_breakdown,
        "question_results": question_results,
    }


# The attempt columns a hand-in response reports
_HAND_IN_STATE = ["status", "current_module_id", "total_score"]

async def _refresh_student_analytics(db: AsyncSession, user_id: int) -> None:
    """Best effort, after the hand-in has committed: a clash with another request
    creating the same analytics row is dropped, never turned into a failed hand-in."""
    try:
        async with db.begin_nested():
            await AnalyticsService(db).update_student_analytics(user_id)
    except IntegrityError:
        logger.warning("Student analytics for user %s not refreshed after a clash", user_id)


def _hand_in_state(attempt: TestAttempt, row: ModuleResult, user: User) -> dict[str, Any]:
    """Where the attempt stands after a hand-in; a mock's student sees no tally."""
    module = next(m for m in attempt.test.modules if m.id == row.module_id)
    state: dict[str, Any] = {
        "status": attempt.status.value,
        "section": module.section.value,
        "module_type": module.module.value,
        "next_module_id": attempt.current_module_id,
        "test_completed": attempt.status == AttemptStatus.COMPLETED,
        "total_score": attempt.total_score,
    }
    if not is_student_view_of_mock(attempt.test, user):
        correct, scorable = attempt_flow.tally(row)
        state["module_score"] = {"correct": correct, "total": scorable}
    return state


@router.post("/{attempt_id}/abandon")
async def abandon_attempt(
    attempt_id: int,
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Abandon an in-progress attempt."""
    result = await db.execute(
        select(TestAttempt)
        .options(selectinload(TestAttempt.test))
        .where(
            TestAttempt.id == attempt_id,
            TestAttempt.user_id == current_user.id,
            TestAttempt.status == AttemptStatus.IN_PROGRESS,
        )
    )
    attempt = result.scalar_one_or_none()

    if not attempt:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Active attempt not found"
        )

    # A practice run from before the test became a mock can still be cleared away
    if is_student_view_of_mock(attempt.test, current_user) and is_mock_sitting(
        attempt.domain_breakdown
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A mock test can't be abandoned. Submit each module to finish.",
        )

    attempt.status = AttemptStatus.ABANDONED
    attempt.completed_at = datetime.now(UTC)

    return {"message": "Attempt abandoned"}


@router.get("/{attempt_id}/review", response_model=AttemptReviewResponse)
async def get_attempt_review(
    attempt_id: int,
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Get full review of a completed attempt with all questions, correct answers,
    user answers, and explanations.
    """
    # Get the attempt with all related data
    result = await db.execute(
        select(TestAttempt)
        .options(
            selectinload(TestAttempt.test).selectinload(Test.modules).selectinload(TestModule.questions).selectinload(Question.passage),
            selectinload(TestAttempt.answers),
            selectinload(TestAttempt.module_results),
        )
        .where(
            TestAttempt.id == attempt_id,
            TestAttempt.user_id == current_user.id,
        )
    )
    attempt = result.scalar_one_or_none()

    if not attempt:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Attempt not found")

    if attempt.status not in [AttemptStatus.COMPLETED, AttemptStatus.ABANDONED]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Can only review completed or abandoned attempts"
        )

    if results_held(attempt.test, current_user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=RESULTS_HELD_DETAIL)
    hide_difficulty = is_student_view_of_mock(attempt.test, current_user)

    # Create a map of user answers by question_id
    user_answers = {a.question_id: a for a in attempt.answers}

    # Get module IDs that were actually used in this attempt
    used_module_ids = {mr.module_id for mr in attempt.module_results}

    # Build module review data
    modules_review = []
    total_correct = 0
    total_questions = 0
    domain_stats: dict[str, dict] = {}

    # Sort modules by section then order
    section_order = {'reading_writing': 0, 'math': 1}
    sorted_modules = sorted(
        [m for m in attempt.test.modules if m.id in used_module_ids],
        key=lambda m: (section_order.get(m.section.value, 99), m.order_index)
    )

    for module in sorted_modules:
        questions_review = []
        sorted_questions = sorted(module.questions, key=lambda q: q.question_number)

        for question in sorted_questions:
            user_answer = user_answers.get(question.id)
            # A question with no key is never marked, and counts nowhere, as in the score
            scorable = marking.is_scorable(question.correct_answer)
            is_correct = user_answer.is_correct if user_answer and scorable else None
            answer_value = user_answer.answer if user_answer else None

            # Track stats
            if scorable:
                total_questions += 1
            if is_correct:
                total_correct += 1

            # Track domain stats
            if question.domain and scorable:
                domain_key = question.domain.value
                if domain_key not in domain_stats:
                    domain_stats[domain_key] = {"correct": 0, "total": 0}
                domain_stats[domain_key]["total"] += 1
                if is_correct:
                    domain_stats[domain_key]["correct"] += 1

            # Build passage response if exists
            passage_data = None
            if question.passage:
                from app.schemas.test import PassageResponse
                passage_data = PassageResponse(
                    id=question.passage.id,
                    title=question.passage.title,
                    content=question.passage.content,
                    source=question.passage.source,
                    author=question.passage.author,
                    word_count=question.passage.word_count,
                    figures=question.passage.figures,
                    genre=question.passage.genre,
                    topic_tags=question.passage.topic_tags,
                    created_at=question.passage.created_at,
                    updated_at=question.passage.updated_at
                )

            questions_review.append(QuestionReviewView(
                id=question.id,
                question_number=question.question_number,
                question_text=question.question_text,
                question_type=question.question_type,
                question_image_url=question.question_image_url,
                question_image_alt=question.question_image_alt,
                options=question.options,
                answer_constraints=question.answer_constraints,
                passage=passage_data,
                correct_answer=question.correct_answer,
                explanation=question.explanation,
                explanation_image_url=question.explanation_image_url,
                explanation_video_url=question.explanation_video_url,
                user_answer=answer_value,
                is_correct=is_correct,
                domain=question.domain,
                difficulty=None if hide_difficulty else question.difficulty,
                time_spent_seconds=user_answer.time_spent_seconds if user_answer else None
            ))

        modules_review.append(ModuleReviewResponse(
            module_id=module.id,
            section=module.section.value,
            module_type=module.module.value,
            difficulty=None if hide_difficulty else module.difficulty.value,
            questions=questions_review
        ))

    # Build summary with domain breakdown
    domain_breakdown = {}
    for domain_key, stats in domain_stats.items():
        accuracy = (stats["correct"] / stats["total"] * 100) if stats["total"] > 0 else 0
        domain_breakdown[domain_key] = {
            "correct": stats["correct"],
            "total": stats["total"],
            "accuracy": round(accuracy, 1)
        }

    summary = {
        "total_correct": total_correct,
        "total_questions": total_questions,
        "accuracy": round((total_correct / total_questions * 100) if total_questions > 0 else 0, 1),
        "by_domain": domain_breakdown
    }

    return AttemptReviewResponse(
        attempt_id=attempt.id,
        test_id=attempt.test_id,
        test_title=attempt.test.title,
        status=attempt.status.value,
        started_at=attempt.started_at,
        completed_at=attempt.completed_at,
        total_score=attempt.total_score,
        reading_writing_scaled_score=attempt.reading_writing_scaled_score,
        math_scaled_score=attempt.math_scaled_score,
        modules=modules_review,
        summary=summary
    )


@router.post("/{attempt_id}/practice-wrong")
async def create_practice_from_wrong(
    attempt_id: int,
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """
    Create a new practice attempt using only the questions the user got wrong
    in a previous attempt.
    """
    # Get the original attempt
    result = await db.execute(
        select(TestAttempt)
        .options(
            selectinload(TestAttempt.test),
            selectinload(TestAttempt.answers),
        )
        .where(
            TestAttempt.id == attempt_id,
            TestAttempt.user_id == current_user.id,
            TestAttempt.status == AttemptStatus.COMPLETED,
        )
    )
    original_attempt = result.scalar_one_or_none()

    if not original_attempt:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Completed attempt not found"
        )

    # Which questions were wrong is part of the review
    if results_held(original_attempt.test, current_user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=RESULTS_HELD_DETAIL)

    # Get wrong answer question IDs
    wrong_question_ids = [
        a.question_id for a in original_attempt.answers
        if a.is_correct is False
    ]

    if not wrong_question_ids:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No wrong answers to practice"
        )

    # Return info about the practice session
    # Note: For a full implementation, you would create a special practice attempt
    # with just these questions. For now, return the question IDs for the frontend
    # to handle practice mode.
    return {
        "original_attempt_id": attempt_id,
        "wrong_question_ids": wrong_question_ids,
        "question_count": len(wrong_question_ids),
        "message": f"Found {len(wrong_question_ids)} questions to practice"
    }
@router.delete("/{attempt_id}")
async def delete_attempt(
    attempt_id: int,
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Delete a test attempt and all its associated data."""
    result = await db.execute(
        select(TestAttempt)
        .options(selectinload(TestAttempt.test))
        .where(
            TestAttempt.id == attempt_id,
            TestAttempt.user_id == current_user.id,
        )
    )
    attempt = result.scalar_one_or_none()

    if not attempt:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Attempt not found"
        )

    # A mock sitting is a record of the exam (and deleting it would allow a second sitting)
    if is_student_view_of_mock(attempt.test, current_user) and is_mock_sitting(
        attempt.domain_breakdown
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Mock test attempts can't be deleted.",
        )

    await db.delete(attempt)
    await db.commit()

    return {"message": "Attempt deleted successfully"}


class EmailReportRequest(BaseModel):
    email: str


@router.post("/{attempt_id}/report/email")
async def email_score_report(
    attempt_id: int,
    data: EmailReportRequest,
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Send an HTML score report email for a completed attempt."""
    result = await db.execute(
        select(TestAttempt)
        .options(selectinload(TestAttempt.test))
        .where(
            TestAttempt.id == attempt_id,
            TestAttempt.user_id == current_user.id,
            TestAttempt.status == AttemptStatus.COMPLETED,
        )
    )
    attempt = result.scalar_one_or_none()

    if not attempt:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Completed attempt not found"
        )

    held = results_held(attempt.test, current_user)
    domain_list = []
    if attempt.domain_breakdown and not held:
        for domain_key, stats in attempt.domain_breakdown.items():
            # "_config" and other "_" keys are attempt metadata, not domains
            if domain_key.startswith("_") or not isinstance(stats, dict):
                continue
            domain_list.append({
                "domain": domain_key,
                "correct": stats.get("correct", 0),
                "total": stats.get("total", 0),
            })

    completed_str = ""
    if attempt.completed_at:
        completed_str = (
            attempt.completed_at.strftime("%B %d, %Y")
            if hasattr(attempt.completed_at, "strftime")
            else str(attempt.completed_at)[:10]
        )

    try:
        await send_score_report_html_email(
            to=data.email,
            attempt_id=attempt_id,
            student_name=current_user.full_name or current_user.email,
            test_title=attempt.test.title if attempt.test else f"Test #{attempt.test_id}",
            completed_at=completed_str,
            total_score=attempt.total_score,
            rw_score=attempt.reading_writing_scaled_score,
            math_score=attempt.math_scaled_score,
            percentile=(
                None if held or cohort_held(attempt.test, current_user) else attempt.percentile
            ),
            domain_breakdown=domain_list,
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to send email: {str(e)}",
        )

    return {"message": f"Report sent to {data.email}"}
