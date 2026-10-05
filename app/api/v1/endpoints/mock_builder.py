"""The mock paper builder: create a paper, see its six slots, import one module at a
time, edit single questions and their pictures, duplicate a paper (mock-test-prompt.md
R6, R8-R10, R13, R14)."""

from typing import Annotated, Any

from fastapi import (
    APIRouter,
    Body,
    Depends,
    File,
    HTTPException,
    Query,
    Response,
    UploadFile,
    status,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import ActiveUser, AdminUser, is_admin
from app.models import Question, Test, TestModule
from app.models.enums import ModuleDifficulty, SATModule, SATSection, TestType
from app.schemas.mock_builder import (
    ImportPrompt,
    MockCreate,
    MockDuplicate,
    ModuleImportResult,
    PaperImportResult,
    PaperState,
)
from app.schemas.test import QuestionResponse, TestResponse
from app.services import paper_edit, paper_import
from app.services.codes import new_access_code
from app.services.import_prompt import LEAD, import_prompt
from app.services.mock_gate import MOCK_DRAFT
from app.services.paper_import import PaperConflictError, PaperImportError

router = APIRouter(prefix="/tests", tags=["Mock builder"])
figures_router = APIRouter(prefix="/figures", tags=["Mock builder"])


def _refused(exc: PaperImportError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail={"message": exc.message, "errors": exc.errors},
    )


def _conflict(exc: PaperConflictError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


async def _paper(db: AsyncSession, test_id: int, *, lock: bool) -> Test:
    test = await (paper_import.lock_mock(db, test_id) if lock else db.get(Test, test_id))
    if test is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Test not found")
    if not test.is_mock:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This test is not a mock paper. Build it in the test builder.",
        )
    return test


async def _board(
    db: AsyncSession, test: Test, modules: list[TestModule] | None = None
) -> dict[str, Any]:
    if modules is None:
        modules = await paper_import.load_modules(db, test.id)
    state = paper_import.paper_state(test, modules, await paper_import.is_entered(db, test.id))
    reason = await paper_edit.content_frozen_reason(db, test)
    state.update(
        content_frozen=reason is not None,
        content_frozen_reason=reason,
        figure_count=await paper_edit.figure_count(db, test.id),
        max_figures=paper_edit.MAX_FIGURES,
    )
    return state


@router.post("/mock", response_model=TestResponse, status_code=status.HTTP_201_CREATED)
async def create_mock(
    data: MockCreate,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> Test:
    """R6: a new draft paper with its entry code. The paper is imported next."""
    test = Test(
        title=data.title,
        description=data.description,
        test_type=TestType.FULL_TEST,
        is_published=False,
        is_mock=True,
        mock_status=MOCK_DRAFT,
        mock_code=await new_access_code(db),
        calculator_allowed=data.calculator_allowed,
        review_on_submit=data.review_on_submit,
        require_queue=data.require_queue,
        require_call=data.require_call,
        owner_id=admin.id,
    )
    db.add(test)
    await db.flush()
    await db.refresh(test)
    return test


@router.get("/{test_id}/paper", response_model=PaperState)
async def get_paper(
    test_id: int,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, Any]:
    """R8: the six-slot board."""
    return await _board(db, await _paper(db, test_id, lock=False))


@router.get("/{test_id}/import-prompt", response_model=ImportPrompt)
async def get_import_prompt(
    test_id: int,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    section: Annotated[SATSection, Query()],
    module: Annotated[SATModule, Query()],
    difficulty: Annotated[ModuleDifficulty, Query()] = ModuleDifficulty.STANDARD,
) -> ImportPrompt:
    """Appendix A: the chatbot prompt for one slot."""
    await _paper(db, test_id, lock=False)
    try:
        prompt = import_prompt(section, module, difficulty)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Module 1 is always standard.",
        ) from None
    return ImportPrompt(prompt=prompt, lead=LEAD)


@router.post("/{test_id}/modules/import", response_model=ModuleImportResult)
async def import_module(
    test_id: int,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    payload: Annotated[Any, Body()],
) -> dict[str, Any]:
    """R9: replace one slot with the module in the file. Ids and figures are kept."""
    test = await _paper(db, test_id, lock=True)
    try:
        await paper_import.refuse_if_entered(db, test)
        await paper_edit.refuse_if_content_frozen(db, test)
        module_in = paper_import.read_module(payload)
        if module_in is None:  # only with allow_empty
            raise PaperImportError("The module has no questions.", ["Add its questions."])
        modules = await paper_import.load_modules(db, test.id)
        others = sum(
            len(m.questions)
            for m in modules
            if (m.section, m.module, m.difficulty) != module_in.slot
        )
        if others + len(module_in.questions) > paper_import.MAX_QUESTIONS:
            raise PaperConflictError(
                f"The paper would have {others + len(module_in.questions)} questions; "
                f"the limit is {paper_import.MAX_QUESTIONS}."
            )
        slots = {(m.section, m.module, m.difficulty) for m in modules} | {module_in.slot}
        paper_import.refuse_breaking_open_paper(test, sorted(slots))
        module, replaced = await paper_import.write_module(db, test, modules, module_in)
        paper_import.finish_paper(test, modules)
        await paper_edit.prune_figures(db, test.id)
    except PaperImportError as exc:
        raise _refused(exc) from None
    except PaperConflictError as exc:
        raise _conflict(exc) from None
    return {
        "module_id": module.id,
        "questions_created": len(module_in.questions),
        "replaced": replaced,
        "paper": await _board(db, test, modules),
    }


@router.post("/{test_id}/import", response_model=PaperImportResult)
async def import_paper(
    test_id: int,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    payload: Annotated[Any, Body()],
) -> PaperImportResult:
    """R10: the whole paper from one file. Slots missing from the file are deleted."""
    test = await _paper(db, test_id, lock=True)
    try:
        await paper_import.refuse_if_entered(db, test)
        await paper_edit.refuse_if_content_frozen(db, test)
        break_minutes, modules_in = paper_import.read_paper(payload)
        paper_import.refuse_breaking_open_paper(test, [m.slot for m in modules_in])
        modules = await paper_import.load_modules(db, test.id)
        replaced = any(m.questions for m in modules)
        wanted = {m.slot for m in modules_in}
        for m in list(modules):
            if (m.section, m.module, m.difficulty) not in wanted:
                await paper_import.delete_module(db, modules, m)
        if break_minutes is not None:
            test.break_minutes = break_minutes
        for module_in in modules_in:
            await paper_import.write_module(db, test, modules, module_in)
        paper_import.finish_paper(test, modules)
        await paper_edit.prune_figures(db, test.id)
    except PaperImportError as exc:
        raise _refused(exc) from None
    except PaperConflictError as exc:
        raise _conflict(exc) from None
    return PaperImportResult(
        questions_created=sum(len(m.questions) for m in modules_in),
        modules_created=len(modules_in),
        replaced=replaced,
    )


# === One question at a time (R13) ===


async def _question(db: AsyncSession, question_id: int) -> tuple[Question, Any, Test]:
    found = await paper_edit.question_for_edit(db, question_id)
    if found is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Question not found")
    question, module, test = found
    if not test.is_mock:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This test is not a mock paper. Edit it in the test builder.",
        )
    return question, module, test


@router.post(
    "/modules/{module_id}/mock-questions",
    response_model=QuestionResponse,
    status_code=status.HTTP_201_CREATED,
)
async def add_mock_question(
    module_id: int,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    payload: Annotated[Any, Body()],
) -> Question:
    """Add question: appended to the end of its slot, under the import rules (R11)."""
    found = await paper_edit.module_for_edit(db, module_id)
    if found is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Module not found")
    module, test = found
    if not test.is_mock:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This test is not a mock paper. Edit it in the test builder.",
        )
    try:
        await paper_edit.refuse_if_content_frozen(db, test)
        q_in = paper_import.read_question(payload, module.section)
        question = await paper_edit.add_question(db, test, module, q_in)
    except PaperImportError as exc:
        raise _refused(exc) from None
    except PaperConflictError as exc:
        raise _conflict(exc) from None
    return await paper_edit.refresh_question(db, question)


@router.put("/questions/{question_id}/mock-question", response_model=QuestionResponse)
async def save_mock_question(
    question_id: int,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    payload: Annotated[Any, Body()],
) -> Question:
    """Save: the editor's fields over the question at its place; its pictures stay."""
    question, module, test = await _question(db, question_id)
    try:
        await paper_edit.refuse_if_content_frozen(db, test)
        q_in = paper_import.read_question(payload, module.section)
        await paper_edit.apply_question(db, question, q_in)
        await paper_edit.prune_figures(db, test.id)
    except PaperImportError as exc:
        raise _refused(exc) from None
    except PaperConflictError as exc:
        raise _conflict(exc) from None
    return await paper_edit.refresh_question(db, question)


# === Pictures (R13) ===


def _place(raw: str) -> paper_edit.Place:
    place = paper_edit.read_place(raw)
    if place is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail='place must be "question", "passage" or "option:<choice id>".',
        )
    return place


@router.put("/questions/{question_id}/figure", response_model=QuestionResponse)
async def set_question_figure(
    question_id: int,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    file: Annotated[UploadFile, File()],
    place: Annotated[str, Query()],
) -> Question:
    """One picture per place (passage, question or a choice); this replaces it."""
    where = _place(place)
    # One byte past the cap tells an oversized file without reading all of it
    content = await file.read(paper_edit.MAX_FIGURE_BYTES + 1)
    if len(content) > paper_edit.MAX_FIGURE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="The picture is over 2 MB.",
        )
    content_type = paper_edit.media_type(content)
    if content_type is None:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="The picture must be a PNG, JPEG or WEBP file.",
        )
    question, _, test = await _question(db, question_id)
    try:
        await paper_edit.refuse_if_content_frozen(db, test)
        await paper_edit.set_figure(db, test, question, where, content, content_type, admin)
    except PaperConflictError as exc:
        raise _conflict(exc) from None
    return await paper_edit.refresh_question(db, question)


@router.delete("/questions/{question_id}/figure", response_model=QuestionResponse)
async def remove_question_figure(
    question_id: int,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    place: Annotated[str, Query()],
) -> Question:
    where = _place(place)
    question, _, test = await _question(db, question_id)
    try:
        await paper_edit.refuse_if_content_frozen(db, test)
        await paper_edit.remove_figure(db, test, question, where)
    except PaperConflictError as exc:
        raise _conflict(exc) from None
    return await paper_edit.refresh_question(db, question)


@figures_router.get("/{key}")
async def get_figure(
    key: str,
    user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> Response:
    """The bytes, for an authenticated fetch (an <img src> can't send the token).

    Staff see every picture; a student only those of the module they are sitting, or
    of a released review of a module they sat. Anything else is a 404.
    """
    not_found = HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    if not paper_edit.is_figure_key(key):
        raise not_found
    blob = await paper_edit.load_figure(db, key)
    if blob is None:
        raise not_found
    if not is_admin(user) and not await paper_edit.may_see_figure(db, user, blob):
        raise not_found
    return Response(
        content=blob.data,
        media_type=blob.content_type,
        headers={
            "Content-Disposition": "inline",
            "X-Content-Type-Options": "nosniff",
            # Opened on its own, the picture still can't run anything on our origin
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Cache-Control": "private, max-age=3600",
        },
    )


# === Duplicate (R14) ===


@router.post(
    "/{test_id}/duplicate", response_model=TestResponse, status_code=status.HTTP_201_CREATED
)
async def duplicate_mock(
    test_id: int,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    data: Annotated[MockDuplicate | None, Body()] = None,
) -> Test:
    """A new draft copy owned by whoever made it, from any status, closed included."""
    source = await _paper(db, test_id, lock=False)
    paper = await paper_edit.duplicate_paper(db, source, data.title if data else None, admin)
    await db.refresh(paper)
    return paper
