from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel as _BaseModel
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.codes import normalise_code
from app.core.database import get_db
from app.core.deps import ActiveUser, AdminUser, is_admin
from app.models import (
    HomeworkPool,
    MockEntry,
    ModuleResult,
    Question,
    Test,
    TestAttempt,
    TestModule,
    User,
)
from app.models.enums import ModuleDifficulty, SATModule, SATSection, TestType
from app.schemas import (
    QuestionCreate,
    QuestionResponse,
    QuestionUpdate,
    TestCreate,
    TestDetailResponse,
    TestListResponse,
    TestModuleCreate,
    TestModuleCreateResponse,
    TestModuleUpdate,
    TestResponse,
    TestUpdate,
)
from app.schemas.test import TestModuleSummary, TestStudentDetailResponse
from app.services import mock_queue, paper_edit, paper_import
from app.services.codes import new_access_code
from app.services.mock_gate import MOCK_CLOSED, MOCK_DRAFT, MOCK_OPEN, MOCK_STATUSES
from app.services.mock_queue import CLOSED_FOR_GOOD

router = APIRouter(prefix="/tests", tags=["Tests"])


async def _has_attempts(db: AsyncSession, test: Test) -> bool:
    """Whether anyone, staff included, has started this test."""
    count = await db.scalar(
        select(func.count()).select_from(TestAttempt).where(TestAttempt.test_id == test.id)
    )
    return bool(count)


async def _refuse_mock_with_homework(db: AsyncSession, test: Test) -> None:
    """A test whose questions sit in a homework pool can't become a mock: homework
    review shows answers, and a mock's answers stay held."""
    pooled = await db.scalar(
        select(func.count())
        .select_from(HomeworkPool)
        .join(Question, HomeworkPool.question_id == Question.id)
        .join(TestModule, Question.module_id == TestModule.id)
        .where(TestModule.test_id == test.id)
    )
    if pooled:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{pooled} question(s) of this test are in course homework pools. "
            "Remove them from the pools before making it a mock.",
        )


SWITCHES_FIXED = "The queue and call settings are fixed once the mock is launched."
MOCK_FOR_GOOD = (
    "A launched mock stays a mock. Duplicate it and turn mock mode off on the copy instead."
)
PUBLISHED_FOR_GOOD = "Launching and closing decide who can reach a mock, so it stays published."


def _start_as_draft(test: Test) -> None:
    """A test that becomes a mock starts as a draft. An open status left over from before
    mock mode was turned off is not trusted: the paper passes the launch checks again."""
    if test.mock_status == MOCK_OPEN:
        test.mock_status = MOCK_DRAFT


def _refuse_fixed_by_launch(test: Test, changes: dict) -> None:
    """Refuse an edit that a launched (open or closed) mock can't take.

    Turning mock mode off would open every held review and let the test be deleted; the
    paper is published, so it would also join the practice list and its modules would lose
    the guards that keep an open paper sittable. From launch on, the code reaches the
    paper only while it is published, and students are told on joining whether there is
    a queue and a call.
    """
    if not test.is_mock or test.mock_status in (None, MOCK_DRAFT):
        return
    if changes.get("is_mock") is False:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=MOCK_FOR_GOOD)
    if "is_published" in changes and changes["is_published"] != test.is_published:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=PUBLISHED_FOR_GOOD)
    if any(
        field in changes and changes[field] != getattr(test, field)
        for field in ("require_queue", "require_call")
    ):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=SWITCHES_FIXED)


async def _move_mock_status(
    db: AsyncSession, test: Test, new_status: str, admin: User
) -> None:
    """Move a mock along draft -> open (active) -> closed (expired), never back.

    Opening is the launch and closing is the close, with all their checks and effects;
    `test` is locked FOR UPDATE with its modules loaded. A move to where the mock
    already is does nothing.
    """
    if new_status not in MOCK_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Status must be draft, active, or expired",
        )
    current = test.mock_status or MOCK_DRAFT
    if new_status == current:
        return
    if not test.is_mock:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only a mock test has a sitting to launch or close.",
        )
    if new_status == MOCK_OPEN:
        await mock_queue.launch(db, test, test.meeting_url, admin)
    elif new_status == MOCK_CLOSED:
        await mock_queue.close(db, test, admin)
    elif current == MOCK_CLOSED:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=CLOSED_FOR_GOOD)
    else:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An open mock can't go back to draft. Close it instead.",
        )


# === Student endpoints ===


@router.get("", response_model=TestListResponse)
async def list_tests(
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    test_type: TestType | None = None,
    section: SATSection | None = None,
    is_premium: bool | None = None,
):
    """List available tests for students.

    Mock tests are reachable only through their access code, so they are left
    out of this list and their codes are never returned.
    """
    query = select(Test).where(
        Test.is_published == True,  # noqa: E712
        Test.is_mock == False,  # noqa: E712
    )

    if test_type:
        query = query.where(Test.test_type == test_type)

    if section:
        query = query.where(Test.section == section)

    if is_premium is not None:
        query = query.where(Test.is_premium == is_premium)

    # Get total count
    count_query = select(func.count()).select_from(query.subquery())
    total = (await db.execute(count_query)).scalar() or 0

    # Apply pagination
    query = query.offset((page - 1) * page_size).limit(page_size)
    query = query.order_by(Test.order_index, Test.created_at.desc())

    result = await db.execute(query)
    tests = result.scalars().all()

    # Enrich with counts
    items = []
    for test in tests:
        module_count = await db.execute(
            select(func.count()).where(TestModule.test_id == test.id)
        )
        question_count = await db.execute(
            select(func.count())
            .select_from(Question)
            .join(TestModule)
            .where(TestModule.test_id == test.id)
        )

        response = TestResponse.model_validate(test)
        response.mock_code = None
        response.module_count = module_count.scalar() or 0
        response.total_questions = question_count.scalar() or 0
        items.append(response)

    return TestListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=(total + page_size - 1) // page_size,
    )


# response_model=None: each branch returns its own schema and is serialized as-is,
# so a union can never coerce a student response into the admin shape.
@router.get("/{test_id}", response_model=None)
async def get_test(
    test_id: int,
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Get test details with modules.

    Admins get every question with its answer (for the test builder). Everyone
    else gets module summaries with question counts only — never answers.
    """
    admin_view = is_admin(current_user)
    query = select(Test).where(Test.id == test_id)

    if admin_view:
        query = query.options(
            selectinload(Test.modules).selectinload(TestModule.questions).selectinload(Question.passage)
        )
    else:
        query = query.options(selectinload(Test.modules).selectinload(TestModule.questions))
        query = query.where(Test.is_published == True)  # noqa: E712

    result = await db.execute(query)
    test = result.scalar_one_or_none()

    if not test:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Test not found")

    if admin_view:
        return TestDetailResponse.model_validate(test)

    if test.is_mock and test.mock_status != MOCK_OPEN:
        has_sat = await db.scalar(
            select(func.count())
            .select_from(TestAttempt)
            .where(TestAttempt.test_id == test.id, TestAttempt.user_id == current_user.id)
        )
        if not has_sat:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Test not found")

    modules = [
        TestModuleSummary(
            id=m.id,
            section=m.section,
            module=m.module,
            # A mock's adaptive structure stays hidden; practice tests need it to pick a module
            difficulty=None if test.is_mock else m.difficulty,
            time_limit_minutes=m.time_limit_minutes,
            order_index=m.order_index,
            question_count=len(m.questions),
        )
        for m in test.modules
    ]
    response = TestStudentDetailResponse.model_validate(
        {**TestResponse.model_validate(test).model_dump(), "modules": modules}
    )
    response.mock_code = None
    # The lifecycle is staff business: when a mock opened, closed or releases its review
    response.mock_status = None
    response.review_released = False
    response.launched_at = None
    response.closed_at = None
    response.review_on_submit = None
    response.module_count = len(modules)
    response.total_questions = sum(m.question_count for m in modules)
    return response


# === Admin endpoints ===


# Not "/admin": GET /{test_id} is declared first and would claim it (422)
@router.get("/admin/all", response_model=TestListResponse)
async def list_all_tests(
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    test_type: TestType | None = None,
    is_published: bool | None = None,
):
    """List all tests including unpublished (admin only)."""
    query = select(Test)

    if test_type:
        query = query.where(Test.test_type == test_type)

    if is_published is not None:
        query = query.where(Test.is_published == is_published)

    count_query = select(func.count()).select_from(query.subquery())
    total = (await db.execute(count_query)).scalar() or 0

    query = query.offset((page - 1) * page_size).limit(page_size)
    query = query.order_by(Test.created_at.desc())

    result = await db.execute(query)
    tests = result.scalars().all()

    items = []
    for test in tests:
        module_count = await db.execute(
            select(func.count()).where(TestModule.test_id == test.id)
        )
        question_count = await db.execute(
            select(func.count())
            .select_from(Question)
            .join(TestModule)
            .where(TestModule.test_id == test.id)
        )

        response = TestResponse.model_validate(test)
        response.module_count = module_count.scalar() or 0
        response.total_questions = question_count.scalar() or 0
        items.append(response)

    return TestListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=(total + page_size - 1) // page_size,
    )


@router.post("", response_model=TestResponse, status_code=status.HTTP_201_CREATED)
async def create_test(
    data: TestCreate,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Create a new test (admin only)."""
    test = Test(**data.model_dump(exclude={"mock_code", "mock_status"}))
    db.add(test)
    await db.flush()
    return test


@router.patch("/{test_id}", response_model=TestResponse)
async def update_test(
    test_id: int,
    data: TestUpdate,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Update a test (admin only)."""
    test = await mock_queue.lock_paper(db, test_id, share=False)

    if not test:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Test not found")

    changes = data.model_dump(exclude_unset=True)
    for switch in ("calculator_allowed", "require_queue", "require_call"):
        if switch in changes and changes[switch] is None:
            del changes[switch]
    _refuse_fixed_by_launch(test, changes)
    # Nor can a draft that students have already entered stop being a mock
    if test.is_mock and changes.get("is_mock") is False and await paper_import.is_entered(
        db, test.id
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This mock has been sat or started, so it stays a mock. Close it instead.",
        )
    if any(
        field in changes and changes[field] != getattr(test, field)
        for field in ("require_queue", "require_call")
    ) and (
        test.mock_status not in (None, MOCK_DRAFT) or await paper_import.is_entered(db, test.id)
    ):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=SWITCHES_FIXED)
    if not test.is_mock and changes.get("is_mock") is True:
        await _refuse_mock_with_homework(db, test)
        # A launch or close below needs to see the mock it acts on
        test.is_mock = True
        _start_as_draft(test)
    # Lifecycle first, so a refused move leaves the other fields untouched
    new_mock_status = changes.pop("mock_status", None)
    if new_mock_status is not None:
        await _move_mock_status(db, test, new_mock_status, admin)
        # A launch in this same request fixes the same fields; the refusal rolls it back
        _refuse_fixed_by_launch(test, changes)
    for field, value in changes.items():
        setattr(test, field, value)
    if test.is_mock and "break_minutes" in changes:
        modules = await paper_import.load_modules(db, test.id)
        paper_import.finish_paper(test, modules)

    return test


@router.delete("/{test_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_test(
    test_id: int,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Delete a test (admin only). A mock that anyone has sat is closed, never deleted."""
    result = await db.execute(select(Test).where(Test.id == test_id))
    test = result.scalar_one_or_none()

    if not test:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Test not found")

    if test.is_mock:
        entered = await db.scalar(
            select(func.count()).select_from(MockEntry).where(MockEntry.test_id == test.id)
        )
        if entered:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Students have entered this mock. Close it instead.",
            )
        if await _has_attempts(db, test):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This mock has been sat or started, so it can't be deleted. "
                "Close it instead.",
            )

    await db.delete(test)


# === Module endpoints ===


_REQUIRED_MODULE_FIELDS = ("section", "module", "difficulty", "time_limit_minutes")


def _slot(m: TestModule) -> tuple[SATSection, SATModule, ModuleDifficulty]:
    return (SATSection(m.section), SATModule(m.module), ModuleDifficulty(m.difficulty))


def _refuse_bad_minutes(minutes: int | None) -> None:
    """R11: a mock module runs 1 to 180 minutes, however the module is written."""
    if minutes is not None and not 1 <= minutes <= 180:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="A module's time limit must be a whole number from 1 to 180 minutes.",
        )


async def _lock_module_test(db: AsyncSession, test_id: int) -> Test:
    test = await paper_import.lock_mock(db, test_id)
    if not test:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Test not found")
    return test


@router.post(
    "/{test_id}/modules",
    response_model=TestModuleCreateResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_module(
    test_id: int,
    data: TestModuleCreate,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Create a module for a test (admin only)."""
    test = await _lock_module_test(db, test_id)

    module = TestModule(**data.model_dump())
    module.test_id = test_id
    if test.is_mock:
        _refuse_bad_minutes(data.time_limit_minutes)
        try:
            await paper_import.refuse_if_entered(db, test)
            if test.mock_status == MOCK_OPEN:
                raise paper_import.PaperConflictError(
                    "This paper is open, so a new module has to come with its questions. "
                    "Import them into the slot instead."
                )
            modules = await paper_import.load_modules(db, test_id)
            if any(_slot(m) == _slot(module) for m in modules):
                raise paper_import.PaperConflictError(
                    "The paper already has a module in that slot."
                )
        except paper_import.PaperConflictError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
        # Set before the flush: on a persistent module this would lazy-load the old list
        module.questions = []
    db.add(module)
    await db.flush()
    if test.is_mock:
        modules.append(module)
        paper_import.finish_paper(test, modules)
        await db.flush()
    await db.refresh(module)
    return module


@router.patch("/modules/{module_id}", response_model=TestModuleCreateResponse)
async def update_module(
    module_id: int,
    data: TestModuleUpdate,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Update a module (admin only)."""
    result = await db.execute(select(TestModule).where(TestModule.id == module_id))
    module = result.scalar_one_or_none()

    if not module:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Module not found")

    changes = data.model_dump(exclude_unset=True)
    test = await _lock_module_test(db, module.test_id)
    if not test.is_mock:
        for field, value in changes.items():
            setattr(module, field, value)
        return module

    _refuse_bad_minutes(changes.get("time_limit_minutes"))
    try:
        await paper_import.refuse_if_entered(db, test)
        modules = await paper_import.load_modules(db, test.id)
        module = next(m for m in modules if m.id == module_id)
        section = changes.get("section")
        if (
            section is not None
            and SATSection(section) != SATSection(module.section)
            and module.questions
        ):
            # R11 checked its questions' domains against the section they came in for
            raise paper_import.PaperConflictError(
                "A module with questions can't move to the other section. "
                "Import the questions into that section's slot instead."
            )
        for field, value in changes.items():
            # The slot and its minutes can't be blanked
            if value is not None or field not in _REQUIRED_MODULE_FIELDS:
                setattr(module, field, value)
        if any(_slot(m) == _slot(module) for m in modules if m is not module):
            raise paper_import.PaperConflictError("The paper already has a module in that slot.")
        paper_import.refuse_breaking_open_paper(test, [_slot(m) for m in modules])
    except paper_import.PaperConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
    paper_import.finish_paper(test, modules)
    return module


@router.delete("/modules/{module_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_module(
    module_id: int,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Delete a module (admin only). A module students have sat is never deleted."""
    result = await db.execute(select(TestModule).where(TestModule.id == module_id))
    module = result.scalar_one_or_none()

    if not module:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Module not found")

    test = await _lock_module_test(db, module.test_id)
    if test.is_mock:
        try:
            await paper_import.refuse_if_entered(db, test)
            modules = await paper_import.load_modules(db, test.id)
            module = next(m for m in modules if m.id == module_id)
            rest = [m for m in modules if m.id != module_id]
            paper_import.refuse_breaking_open_paper(
                test,
                [_slot(m) for m in rest],
                questions_after=sum(len(m.questions) for m in rest),
            )
            await paper_import.delete_module(db, modules, module)
        except paper_import.PaperConflictError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
        paper_import.finish_paper(test, modules)
        await paper_edit.prune_figures(db, test.id)
        return

    sat = await db.scalar(
        select(func.count()).select_from(ModuleResult).where(ModuleResult.module_id == module_id)
    )
    if sat:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Students have sat this module, so deleting it would delete their results.",
        )
    await db.delete(module)


# === Question endpoints ===


@router.post(
    "/modules/{module_id}/questions",
    response_model=QuestionResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_question(
    module_id: int,
    data: QuestionCreate,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Create a question in a module (admin only).

    On a mock paper it goes to the end of its slot, under the paper's freeze gates.
    """
    found = await paper_edit.module_for_edit(db, module_id)
    if found is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Module not found")
    module, test = found

    question_data = data.model_dump()
    question_data["module_id"] = module_id
    if test.is_mock:
        try:
            await paper_edit.refuse_if_content_frozen(db, test)
            question_data["question_number"] = await paper_edit.next_number(db, test, module)
        except paper_import.PaperConflictError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None

    # Convert options to dict format for JSONB
    if question_data.get("options"):
        question_data["options"] = [
            opt.model_dump() if hasattr(opt, "model_dump") else opt
            for opt in question_data["options"]
        ]

    # Convert answer_constraints to dict
    if question_data.get("answer_constraints"):
        constraints = question_data["answer_constraints"]
        question_data["answer_constraints"] = (
            constraints.model_dump() if hasattr(constraints, "model_dump") else constraints
        )

    question = Question(**question_data)
    db.add(question)
    await db.flush()
    await db.refresh(question, attribute_names=["passage"])
    return question


@router.get("/modules/{module_id}/questions", response_model=list[QuestionResponse])
async def list_module_questions(
    module_id: int,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """List all questions in a module (admin only)."""
    result = await db.execute(
        select(Question)
        .where(Question.module_id == module_id)
        .options(selectinload(Question.passage))
        .order_by(Question.question_number)
    )
    return result.scalars().all()


@router.patch("/questions/{question_id}", response_model=QuestionResponse)
async def update_question(
    question_id: int,
    data: QuestionUpdate,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Update a question (admin only).

    A mock paper's question keeps its place, and can't change once the paper is frozen.
    """
    found = await paper_edit.question_for_edit(db, question_id)
    if found is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Question not found")
    question, _, test = found

    update_data = data.model_dump(exclude_unset=True)
    if test.is_mock:
        try:
            await paper_edit.refuse_if_content_frozen(db, test)
        except paper_import.PaperConflictError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
        number = update_data.pop("question_number", None)
        if number is not None and number != question.question_number:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A mock paper's questions keep their order. "
                "Re-import the module to reorder it.",
            )

    # Convert nested objects
    if "options" in update_data and update_data["options"]:
        update_data["options"] = [
            opt.model_dump() if hasattr(opt, "model_dump") else opt
            for opt in update_data["options"]
        ]

    if "answer_constraints" in update_data and update_data["answer_constraints"]:
        constraints = update_data["answer_constraints"]
        update_data["answer_constraints"] = (
            constraints.model_dump() if hasattr(constraints, "model_dump") else constraints
        )

    for field, value in update_data.items():
        setattr(question, field, value)

    await db.flush()
    if test.is_mock:
        await paper_edit.prune_figures(db, test.id)
    await db.refresh(question, attribute_names=["passage"])
    return question


@router.delete("/questions/{question_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_question(
    question_id: int,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Delete a question (admin only).

    On a mock paper the rest of its slot is numbered 1..n again and its pictures go.
    """
    found = await paper_edit.question_for_edit(db, question_id)
    if found is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Question not found")
    question, _, test = found

    if test.is_mock:
        try:
            await paper_edit.refuse_if_content_frozen(db, test)
            await paper_edit.delete_question(db, test, question)
        except paper_import.PaperConflictError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
        return

    await db.delete(question)


# === Mock test endpoints ===


class AccessByCodeRequest(_BaseModel):
    code: str


class MockStatusRequest(_BaseModel):
    status: str  # draft | active | expired


@router.post("/access-by-code", response_model=TestResponse)
async def access_test_by_code(
    data: AccessByCodeRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Access a mock test by its code (no auth required).

    Every miss gets the same answer, so the endpoint never confirms that a code exists.
    """
    code = normalise_code(data.code)
    result = await db.execute(
        select(Test).where(
            Test.mock_code == code,
            Test.is_mock == True,  # noqa: E712
            Test.mock_status == "active",
            Test.is_published == True,  # noqa: E712
        )
    )
    test = result.scalars().first() if code else None
    if not test:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invalid or expired code")

    module_count = await db.execute(select(func.count()).where(TestModule.test_id == test.id))
    question_count = await db.execute(
        select(func.count())
        .select_from(Question)
        .join(TestModule)
        .where(TestModule.test_id == test.id)
    )
    response = TestResponse.model_validate(test)
    response.mock_code = None
    response.module_count = module_count.scalar() or 0
    response.total_questions = question_count.scalar() or 0
    return response


@router.post("/{test_id}/generate-code", response_model=TestResponse)
async def generate_mock_code(
    test_id: int,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Generate a new mock test code (admin only).

    Only the code changes: a draft stays a draft and an open mock stays open. Launch is
    its own step, with its own checks. A test that isn't a mock yet becomes a draft
    mock.
    """
    result = await db.execute(select(Test).where(Test.id == test_id).with_for_update())
    test = result.scalar_one_or_none()
    if not test:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Test not found")
    if test.review_released:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This mock's answers are released, so it stays closed. "
            "Create a new mock for another sitting.",
        )

    if not test.is_mock:
        await _refuse_mock_with_homework(db, test)
        _start_as_draft(test)
    test.is_mock = True
    if test.mock_status is None:
        test.mock_status = MOCK_DRAFT
    test.mock_code = await new_access_code(db)
    await db.commit()
    await db.refresh(test)

    module_count = await db.execute(select(func.count()).where(TestModule.test_id == test.id))
    question_count = await db.execute(
        select(func.count())
        .select_from(Question)
        .join(TestModule)
        .where(TestModule.test_id == test.id)
    )
    response = TestResponse.model_validate(test)
    response.module_count = module_count.scalar() or 0
    response.total_questions = question_count.scalar() or 0
    return response


@router.patch("/{test_id}/mock-status")
async def update_mock_status(
    test_id: int,
    data: MockStatusRequest,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Move a mock forward (admin only): "active" launches it with its stored call link,
    "expired" closes it. It never moves back."""
    test = await mock_queue.lock_paper(db, test_id, share=False)
    if not test:
        raise HTTPException(status_code=404, detail="Test not found")

    await _move_mock_status(db, test, data.status, admin)
    await db.commit()
    return {"status": test.mock_status or MOCK_DRAFT, "mock_code": test.mock_code}


@router.post("/{test_id}/release-review", response_model=TestResponse)
async def release_mock_review(
    test_id: int,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> TestResponse:
    """Open the answers, explanations and skill breakdown of a closed mock (admin only).

    One-way. Closing and releasing are separate so staff can close today and release
    after a make-up sitting.
    """
    test = (
        await db.execute(select(Test).where(Test.id == test_id).with_for_update())
    ).scalar_one_or_none()
    if not test:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Test not found")
    if not test.is_mock:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only a mock test holds its review back",
        )
    if test.mock_status != MOCK_CLOSED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Close the mock before releasing its review.",
        )
    # An admin's own preview doesn't hold the release up
    still_sitting = await mock_queue.still_sitting(db, test.id)
    if still_sitting:
        who = "1 student is" if still_sitting == 1 else f"{still_sitting} students are"
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{who} still sitting this mock. Release the review after they hand in.",
        )

    # Conditional, so a double click or a second tab is harmless
    released = await db.execute(
        update(Test)
        .where(
            Test.id == test.id,
            Test.mock_status == MOCK_CLOSED,
        )
        .values(review_released=True)
        .execution_options(synchronize_session=False)
    )
    if released.rowcount == 0:  # type: ignore[attr-defined]
        # Reopened by someone else since this request read it
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Close the mock before releasing its review.",
        )
    await db.commit()
    await db.refresh(test)

    response = TestResponse.model_validate(test)
    response.module_count = await db.scalar(
        select(func.count()).where(TestModule.test_id == test.id)
    ) or 0
    response.total_questions = await db.scalar(
        select(func.count()).select_from(Question).join(TestModule)
        .where(TestModule.test_id == test.id)
    ) or 0
    return response
