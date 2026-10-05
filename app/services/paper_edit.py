"""Editing a mock paper after import (mock-test-prompt.md R13, R14).

One question at a time, its pictures, the two freeze levels, and duplicating a paper.

Pictures are FigureBlob rows served by an authenticated endpoint, never from /static.
A question, a passage or a choice points at its picture by URL
(`/api/v1/figures/<key>`); nothing else links a blob to a question, so after every
write that can drop a URL the paper's unreferenced blobs are deleted
(`prune_figures`). Nothing here commits; the endpoints own the transaction.
"""

import copy
import hashlib
import re
import secrets
from collections.abc import Iterable
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload, undefer

from app.core import wallclock
from app.core.config import settings
from app.core.images import sniff_image_extension
from app.models import (
    FigureBlob,
    MockEntry,
    Passage,
    Question,
    Test,
    TestAttempt,
    TestModule,
    User,
)
from app.models.enums import AttemptStatus
from app.models.mock import MockEntryStatus
from app.services.codes import new_access_code
from app.services.mock_events import utc
from app.services.mock_gate import MOCK_CLOSED, MOCK_DRAFT, results_held
from app.services.paper_import import (
    _PARK,
    MAX_QUESTIONS,
    PaperConflictError,
    QuestionIn,
    delete_unused_passages,
    is_entered,
    load_modules,
    option_images,
    question_text_with_note,
    word_count,
)
from app.services.sitting import GRACE

MAX_FIGURE_BYTES = 2 * 1024 * 1024
MAX_FIGURES = 80
COPY_SUFFIX = " (copy)"
TITLE_LIMIT = 200

_MEDIA_TYPES = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}
_KEY = re.compile(r"[0-9a-f]{32}")
# Ours only: the API prefix, optionally behind an origin. Another host's /figures/ is
# an ordinary picture URL.
_FIGURE_URL = re.compile(
    r"^(?:https?://[^/?#]+)?"
    + re.escape(settings.api_v1_prefix)
    + r"/figures/([0-9a-f]{32})(?:[?#].*)?$"
)
_PLACEHOLDER = re.compile(r"\s*\[IMAGE: [^\]]*\]")
_EMPTY_PARAGRAPH = re.compile(r"<p>\s*</p>")

# A student who has started, or whose seat ended, freezes the paper's content
_STARTED = (MockEntryStatus.IN_PROGRESS, MockEntryStatus.SUBMITTED, MockEntryStatus.EXPIRED)

# ("question", None), ("passage", None) or ("option", <choice id>)
Place = tuple[str, str | None]


# === Figure URLs ===


def figure_url(key: str) -> str:
    return f"{settings.api_v1_prefix}/figures/{key}"


def figure_key(url: object) -> str | None:
    """The blob key in one of our figure URLs, or None for any other URL."""
    if not isinstance(url, str):
        return None
    match = _FIGURE_URL.match(url)
    return match.group(1) if match else None


def is_figure_key(key: str) -> bool:
    return bool(_KEY.fullmatch(key))


def media_type(content: bytes) -> str | None:
    """PNG, JPEG or WEBP by magic number. Never SVG: an SVG is a script document."""
    ext = sniff_image_extension(content)
    return _MEDIA_TYPES.get(ext) if ext else None


def _exam_urls(
    question_image_url: str | None,
    options: list[dict[str, Any]] | None,
    passage_figures: list[dict[str, Any]] | None,
) -> list[Any]:
    """The picture URLs a student sees while sitting the question."""
    urls: list[Any] = [question_image_url]
    urls += [o.get("image_url") for o in options or [] if isinstance(o, dict)]
    urls += [f.get("url") for f in passage_figures or [] if isinstance(f, dict)]
    return urls


def _keys(urls: Iterable[Any]) -> set[str]:
    return {key for key in map(figure_key, urls) if key}


def question_figure_keys(question: Question) -> set[str]:
    """Every figure a question points at. Its passage must be loaded."""
    passage = question.passage
    urls = _exam_urls(
        question.question_image_url,
        question.options,
        passage.figures if passage is not None else None,
    )
    return _keys([*urls, question.explanation_image_url])


# === Freeze gates (R13) ===


async def content_frozen_reason(db: AsyncSession, test: Test) -> str | None:
    """Why the paper's text, keys and pictures can no longer change, or None.

    The shape freeze (anyone entered, even only queued) is `paper_import.is_entered`.
    This one is later: the paper closed, or a student started. Until then a teacher can
    still fix a key or add a missing diagram while students wait in the queue.
    """
    if test.mock_status == MOCK_CLOSED:
        return "This paper is closed, so its questions can no longer change."
    started = await db.scalar(
        select(func.count())
        .select_from(MockEntry)
        .where(MockEntry.test_id == test.id, MockEntry.status.in_(_STARTED))
    )
    if not started:
        started = await db.scalar(
            select(func.count()).select_from(TestAttempt).where(TestAttempt.test_id == test.id)
        )
    if started:
        return "Students have started this paper, so its questions can no longer change."
    return None


async def refuse_if_content_frozen(db: AsyncSession, test: Test) -> None:
    reason = await content_frozen_reason(db, test)
    if reason:
        raise PaperConflictError(f"{reason} Duplicate it to build a corrected paper.")


async def refuse_if_shape_frozen(db: AsyncSession, test: Test) -> None:
    if await is_entered(db, test.id):
        raise PaperConflictError(
            "Someone has entered this paper, so questions can no longer be added or "
            "deleted. Duplicate it to build a corrected paper."
        )


async def passage_frozen_reason(db: AsyncSession, passage_id: int) -> str | None:
    """Why a passage can't change: a frozen mock paper shows it. None if none does."""
    papers = (
        await db.execute(
            select(Test)
            .join(TestModule, TestModule.test_id == Test.id)
            .join(Question, Question.module_id == TestModule.id)
            .where(Question.passage_id == passage_id, Test.is_mock.is_(True))
            .distinct()
        )
    ).scalars()
    for paper in papers:
        if await content_frozen_reason(db, paper) is not None:
            return (
                f'The mock paper "{paper.title}" uses this passage and can no longer '
                "change. Duplicate the paper to build a corrected one."
            )
    return None


async def refuse_if_mock_module(db: AsyncSession, module_id: int) -> None:
    """Bulk and OCR imports append numbered questions with no checks; a mock paper
    takes questions only from its board, under its import rules and freeze gates."""
    is_mock = await db.scalar(
        select(Test.is_mock)
        .join(TestModule, TestModule.test_id == Test.id)
        .where(TestModule.id == module_id)
    )
    if is_mock:
        raise PaperConflictError("Add questions to a mock paper from its board.")


# === Loading ===


async def question_for_edit(
    db: AsyncSession, question_id: int
) -> tuple[Question, TestModule, Test] | None:
    """The question, its module and its paper, with the paper row locked first."""
    module_id = await db.scalar(select(Question.module_id).where(Question.id == question_id))
    if module_id is None:
        return None
    test_id = await db.scalar(select(TestModule.test_id).where(TestModule.id == module_id))
    if test_id is None:
        return None
    test = (await db.execute(select(Test).where(Test.id == test_id).with_for_update())).scalar_one()
    question = (
        await db.execute(
            select(Question)
            .where(Question.id == question_id)
            .options(selectinload(Question.passage))
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if question is None or question.module_id != module_id:
        return None  # moved or deleted while we waited for the lock
    module = await db.get(TestModule, module_id)
    assert module is not None
    return question, module, test


async def module_for_edit(db: AsyncSession, module_id: int) -> tuple[TestModule, Test] | None:
    test_id = await db.scalar(select(TestModule.test_id).where(TestModule.id == module_id))
    if test_id is None:
        return None
    test = (await db.execute(select(Test).where(Test.id == test_id).with_for_update())).scalar_one()
    module = await db.get(TestModule, module_id)
    if module is None:
        return None
    return module, test


async def refresh_question(db: AsyncSession, question: Question) -> Question:
    await db.flush()
    await db.refresh(question, attribute_names=["passage"])
    return question


# === Editing one question ===


async def _passage_is_shared(db: AsyncSession, passage: Passage, question: Question) -> bool:
    if passage.id is None:
        return False
    others = await db.scalar(
        select(func.count())
        .select_from(Question)
        .where(Question.passage_id == passage.id, Question.id != question.id)
    )
    return bool(others)


def _copy_passage(passage: Passage) -> Passage:
    return Passage(
        title=passage.title,
        content=passage.content,
        source=passage.source,
        author=passage.author,
        word_count=passage.word_count,
        figures=[dict(f) for f in passage.figures] if passage.figures else None,
        genre=passage.genre,
        topic_tags=list(passage.topic_tags) if passage.topic_tags else None,
    )


async def own_passage(db: AsyncSession, question: Question, *, create: bool) -> Passage | None:
    """The question's passage, copied first if another question shares it, so an edit
    made through one question never changes another. `create` adds an empty one."""
    passage = question.passage
    if passage is None:
        if not create:
            return None
        passage = Passage(content="", word_count=0)
        question.passage = passage
        return passage
    if await _passage_is_shared(db, passage, question):
        passage = _copy_passage(passage)
        question.passage = passage
    return passage


async def set_passage_text(db: AsyncSession, question: Question, html: str | None) -> None:
    old = question.passage
    if html is None:
        if old is not None and not old.figures:
            question.passage = None
            await db.flush()
            await delete_unused_passages(db, [old])
        elif old is not None and old.content:
            passage = await own_passage(db, question, create=False)
            assert passage is not None
            passage.content, passage.word_count = "", 0
        return
    if old is not None and old.content == html:
        return
    passage = await own_passage(db, question, create=True)
    assert passage is not None
    passage.content = html
    passage.word_count = word_count(html)


async def apply_question(db: AsyncSession, question: Question, q_in: QuestionIn) -> None:
    """Save the editor's fields over a question, keeping its pictures (R13)."""
    question.question_type = q_in.question_type
    question.question_text = question_text_with_note(question, q_in)
    question.options = option_images(question, q_in)
    question.correct_answer = q_in.correct_answer
    question.explanation = q_in.explanation
    question.domain = q_in.domain
    question.skill_tags = q_in.skill_tags
    await set_passage_text(db, question, q_in.passage)


async def next_number(db: AsyncSession, test: Test, module: TestModule) -> int:
    """The number a new question takes at the end of its slot, if the paper may grow."""
    await refuse_if_shape_frozen(db, test)
    total = await db.scalar(
        select(func.count())
        .select_from(Question)
        .join(TestModule, Question.module_id == TestModule.id)
        .where(TestModule.test_id == test.id)
    )
    if (total or 0) + 1 > MAX_QUESTIONS:
        raise PaperConflictError(f"The paper already has {MAX_QUESTIONS} questions, the limit.")
    last = await db.scalar(
        select(func.max(Question.question_number)).where(Question.module_id == module.id)
    )
    return (last or 0) + 1


async def add_question(
    db: AsyncSession, test: Test, module: TestModule, q_in: QuestionIn
) -> Question:
    """Add question appends to the end of its slot."""
    question = Question(module_id=module.id, question_number=await next_number(db, test, module))
    db.add(question)
    await apply_question(db, question, q_in)
    await db.flush()
    return question


async def delete_question(db: AsyncSession, test: Test, question: Question) -> None:
    """Delete one question and number the rest of its slot 1..n again."""
    await refuse_if_shape_frozen(db, test)
    rest = list(
        (
            await db.execute(
                select(Question)
                .where(Question.module_id == question.module_id, Question.id != question.id)
                .order_by(Question.question_number, Question.id)
            )
        ).scalars()
    )
    if not rest:
        raise PaperConflictError(
            "This is the module's only question. Delete the module on the board instead."
        )
    passage = question.passage
    await db.delete(question)
    await db.flush()
    if passage is not None:
        await delete_unused_passages(db, [passage])
    for n, q in enumerate(rest):
        q.question_number = _PARK + n
    await db.flush()
    for n, q in enumerate(rest, start=1):
        q.question_number = n
    await db.flush()
    await prune_figures(db, test.id)


# === Pictures ===


def read_place(raw: str) -> Place | None:
    """`question`, `passage` or `option:<id>`."""
    if raw in ("question", "passage"):
        return (raw, None)
    if raw.startswith("option:") and 1 <= len(raw) - 7 <= 4:
        return ("option", raw[7:])
    return None


def _without_placeholder(html: str | None) -> str | None:
    if not html:
        return html
    return _EMPTY_PARAGRAPH.sub("", _PLACEHOLDER.sub("", html)).strip()


def _url_at(question: Question, place: Place) -> str | None:
    kind, option_id = place
    if kind == "question":
        return question.question_image_url
    if kind == "passage":
        figures = question.passage.figures if question.passage is not None else None
        return figures[0].get("url") if figures else None
    for option in question.options or []:
        if isinstance(option, dict) and option.get("id") == option_id:
            return option.get("image_url")
    return None


def _has_option(question: Question, option_id: str | None) -> bool:
    return any(isinstance(o, dict) and o.get("id") == option_id for o in question.options or [])


async def figure_count(db: AsyncSession, test_id: int) -> int:
    return (
        await db.scalar(
            select(func.count()).select_from(FigureBlob).where(FigureBlob.test_id == test_id)
        )
    ) or 0


async def set_figure(
    db: AsyncSession,
    test: Test,
    question: Question,
    place: Place,
    content: bytes,
    content_type: str,
    user: User,
) -> None:
    """One picture per place: this replaces whatever was there."""
    kind, option_id = place
    if kind == "option" and not _has_option(question, option_id):
        raise PaperConflictError(f'The question has no choice "{option_id}".')
    replacing = figure_key(_url_at(question, place)) is not None
    if await figure_count(db, test.id) - int(replacing) >= MAX_FIGURES:
        raise PaperConflictError(f"A paper holds up to {MAX_FIGURES} pictures.")

    key = secrets.token_hex(16)
    db.add(
        FigureBlob(
            storage_key=key,
            test_id=test.id,
            content_type=content_type,
            byte_size=len(content),
            sha256=hashlib.sha256(content).hexdigest(),
            data=content,
            created_by_id=user.id,
        )
    )
    url = figure_url(key)
    if kind == "question":
        question.question_image_url = url
        question.question_text = _without_placeholder(question.question_text) or ""
    elif kind == "passage":
        passage = await own_passage(db, question, create=True)
        assert passage is not None
        passage.figures = [{"url": url, "alt": None, "caption": None}]
    else:
        options = []
        for option in question.options or []:
            option = dict(option)
            if option.get("id") == option_id:
                option["image_url"] = url
                option["text"] = _without_placeholder(option.get("text")) or ""
            options.append(option)
        question.options = options
    await db.flush()
    await prune_figures(db, test.id)


async def remove_figure(db: AsyncSession, test: Test, question: Question, place: Place) -> None:
    kind, option_id = place
    if kind == "question":
        question.question_image_url = None
        question.question_image_alt = None
    elif kind == "passage":
        if question.passage is not None and question.passage.figures:
            passage = await own_passage(db, question, create=False)
            assert passage is not None
            passage.figures = None
    else:
        if not _has_option(question, option_id):
            raise PaperConflictError(f'The question has no choice "{option_id}".')
        options = []
        for option in question.options or []:
            option = dict(option)
            if option.get("id") == option_id:
                option["image_url"] = None
                option.pop("image_alt", None)
            options.append(option)
        question.options = options
    await db.flush()
    await prune_figures(db, test.id)


async def _figure_rows(db: AsyncSession, test_id: int) -> list[Any]:
    return list(
        await db.execute(
            select(
                Question.module_id,
                Question.question_image_url,
                Question.explanation_image_url,
                Question.options,
                Passage.figures,
            )
            .join(TestModule, Question.module_id == TestModule.id)
            .outerjoin(Passage, Question.passage_id == Passage.id)
            .where(TestModule.test_id == test_id)
        )
    )


async def prune_figures(db: AsyncSession, test_id: int) -> None:
    """Delete the paper's pictures that no question, choice or passage points at."""
    await db.flush()
    used: set[str] = set()
    for _, image_url, explanation_url, options, figures in await _figure_rows(db, test_id):
        used |= _keys([*_exam_urls(image_url, options, figures), explanation_url])
    stmt = delete(FigureBlob).where(FigureBlob.test_id == test_id)
    if used:
        stmt = stmt.where(FigureBlob.storage_key.not_in(used))
    await db.execute(stmt.execution_options(synchronize_session=False))


def _module_open(attempt: TestAttempt) -> bool:
    """Whether the sitting's current module is still open: not during the break, nor
    once its time and the grace are out, before the clock has been walked."""
    if attempt.on_break_until is not None:
        return False
    deadline = attempt.module_deadline_at
    return deadline is None or utc(deadline) + GRACE >= wallclock.now()


async def may_see_figure(db: AsyncSession, user: User, blob: FigureBlob) -> bool:
    """R13: a student sees a picture only in the module they are sitting, or in the
    released review of a module they sat. Staff are checked by the caller."""
    if blob.test_id is None:
        return False
    test = await db.get(Test, blob.test_id)
    if test is None:
        return False
    in_exam: set[int] = set()
    in_review: set[int] = set()
    for module_id, image_url, explanation_url, options, figures in await _figure_rows(db, test.id):
        if blob.storage_key in _keys(_exam_urls(image_url, options, figures)):
            in_exam.add(module_id)
        elif figure_key(explanation_url) == blob.storage_key:
            in_review.add(module_id)
    if not in_exam and not in_review:
        return False
    attempts = (
        await db.execute(
            select(TestAttempt)
            .where(TestAttempt.test_id == test.id, TestAttempt.user_id == user.id)
            .options(selectinload(TestAttempt.module_results))
        )
    ).scalars()
    for attempt in attempts:
        if (
            attempt.status == AttemptStatus.IN_PROGRESS
            and attempt.current_module_id in in_exam
            and _module_open(attempt)
        ):
            return True
        if attempt.status in (AttemptStatus.COMPLETED, AttemptStatus.ABANDONED) and (
            not results_held(test, user)
        ):
            sat = {r.module_id for r in attempt.module_results}
            if sat & (in_exam | in_review):
                return True
    return False


async def load_figure(db: AsyncSession, key: str) -> FigureBlob | None:
    return (
        await db.execute(
            select(FigureBlob)
            .where(FigureBlob.storage_key == key)
            .options(undefer(FigureBlob.data))
        )
    ).scalar_one_or_none()


# === Duplicate (R14) ===

_NOT_COPIED = frozenset(
    {"id", "module_id", "passage_id", "created_at", "updated_at", "times_answered", "times_correct"}
)


def copy_title(title: str) -> str:
    return title[: TITLE_LIMIT - len(COPY_SUFFIX)] + COPY_SUFFIX


async def duplicate_paper(db: AsyncSession, source: Test, title: str | None, owner: User) -> Test:
    """A new draft with the same settings, modules, questions and picture bytes.

    Not copied: the entry code, meeting URL, launch and close times, review release,
    entries and results. A picture whose bytes are gone is dropped.
    """
    modules = await load_modules(db, source.id)
    paper = Test(
        title=title or copy_title(source.title),
        description=source.description,
        test_type=source.test_type,
        section=source.section,
        time_limit_minutes=source.time_limit_minutes,
        is_published=False,
        is_premium=source.is_premium,
        order_index=source.order_index,
        is_mock=True,
        mock_code=await new_access_code(db),
        mock_status=MOCK_DRAFT,
        owner_id=owner.id,
        break_minutes=source.break_minutes,
        calculator_allowed=source.calculator_allowed,
        require_queue=source.require_queue,
        require_call=source.require_call,
        review_on_submit=source.review_on_submit,
    )
    db.add(paper)
    await db.flush()

    keys = set().union(*(question_figure_keys(q) for m in modules for q in m.questions))
    new_keys: dict[str, str] = {}
    if keys:
        blobs = (
            await db.execute(
                select(FigureBlob)
                .where(FigureBlob.test_id == source.id, FigureBlob.storage_key.in_(keys))
                .options(undefer(FigureBlob.data))
            )
        ).scalars()
        for blob in blobs:
            new_keys[blob.storage_key] = secrets.token_hex(16)
            db.add(
                FigureBlob(
                    storage_key=new_keys[blob.storage_key],
                    test_id=paper.id,
                    content_type=blob.content_type,
                    byte_size=blob.byte_size,
                    sha256=blob.sha256,
                    data=blob.data,
                    created_by_id=owner.id,
                )
            )

    def remap(url: str | None) -> str | None:
        key = figure_key(url)
        if key is None:
            return url
        return figure_url(new_keys[key]) if key in new_keys else None

    passages: dict[int, Passage] = {}
    columns = [c.key for c in Question.__table__.columns if c.key not in _NOT_COPIED]
    for m in modules:
        new_module = TestModule(
            test_id=paper.id,
            section=m.section,
            module=m.module,
            difficulty=m.difficulty,
            time_limit_minutes=m.time_limit_minutes,
            order_index=m.order_index,
            title=m.title,
            scale_min=m.scale_min,
            scale_max=m.scale_max,
        )
        new_module.questions = []
        db.add(new_module)
        for q in sorted(m.questions, key=lambda q: (q.question_number, q.id)):
            new_q = Question(**{c: copy.deepcopy(getattr(q, c)) for c in columns})
            new_q.times_answered = 0
            new_q.times_correct = 0
            new_q.question_image_url = remap(q.question_image_url)
            if new_q.question_image_url is None:
                new_q.question_image_alt = None
            new_q.explanation_image_url = remap(q.explanation_image_url)
            if q.options:
                options = []
                for option in q.options:
                    option = dict(option)
                    if option.get("image_url"):
                        option["image_url"] = remap(option["image_url"])
                        if option["image_url"] is None:
                            option.pop("image_alt", None)
                    options.append(option)
                new_q.options = options
            if q.passage is not None:
                passage = passages.get(q.passage.id)
                if passage is None:
                    passage = _copy_passage(q.passage)
                    figures = [
                        {**f, "url": remap(f.get("url"))}
                        for f in q.passage.figures or []
                        if isinstance(f, dict)
                    ]
                    passage.figures = [f for f in figures if f["url"]] or None
                    passages[q.passage.id] = passage
                new_q.passage = passage
            new_module.questions.append(new_q)
    await db.flush()
    return paper
