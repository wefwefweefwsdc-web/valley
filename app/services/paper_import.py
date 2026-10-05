"""Building a mock paper one module at a time (mock-test-prompt.md R8-R11).

A paper is a mock Test; its six slots are (section, module, difficulty) rows of
test_modules. Importing a module replaces that one slot in place: the module row and
the question rows keep their ids, and each question keeps the figures of the question
at the same position, so re-importing a corrected file never loses uploaded images.

`read_module` and `read_paper` validate a file strictly and never guess: a file the
chatbot got wrong is refused with a readable list of what to fix. The write helpers
then assume valid input. Nothing here commits; the endpoints own the transaction.
"""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import MockEntry, Passage, Question, Test, TestAttempt, TestModule
from app.models.enums import (
    ModuleDifficulty,
    QuestionDomain,
    QuestionType,
    SATModule,
    SATSection,
)
from app.services.html_clean import clean_html
from app.services.mock_gate import MOCK_OPEN
from app.services.routing import SECTION_ORDER, SectionRoute, classify_section
from app.services.sitting import paper_minutes

MAX_QUESTIONS = 200
MAX_MODULES = 12
MAX_ERRORS = 50
DEFAULT_BREAK_MINUTES = 10
DEFAULT_MINUTES = {SATSection.READING_WRITING: 32, SATSection.MATH: 35}
SECTION_LABELS = {SATSection.READING_WRITING: "Reading and Writing", SATSection.MATH: "Math"}

_MODULE_ORDER = (SATModule.MODULE_1, SATModule.MODULE_2)
_DIFFICULTY_ORDER = (ModuleDifficulty.STANDARD, ModuleDifficulty.EASIER, ModuleDifficulty.HARDER)
# The board always draws these three cards per section
BOARD_SLOTS = (
    (SATModule.MODULE_1, ModuleDifficulty.STANDARD),
    (SATModule.MODULE_2, ModuleDifficulty.EASIER),
    (SATModule.MODULE_2, ModuleDifficulty.HARDER),
)

# Question numbers are parked this high while a slot is renumbered, so the
# (module_id, question_number) unique constraint never sees two rows collide
_PARK = 1_000_000

_OPTION_ID = re.compile(r"[A-Za-z0-9]{1,4}")
_NUMBERING_KEYS = ("position", "question_number", "number")

_READING_WRITING_DOMAINS = frozenset(
    {
        QuestionDomain.INFORMATION_AND_IDEAS,
        QuestionDomain.CRAFT_AND_STRUCTURE,
        QuestionDomain.EXPRESSION_OF_IDEAS,
        QuestionDomain.STANDARD_ENGLISH_CONVENTIONS,
    }
)
_DOMAIN_NAMES = {
    QuestionDomain.INFORMATION_AND_IDEAS: "Information and Ideas",
    QuestionDomain.CRAFT_AND_STRUCTURE: "Craft and Structure",
    QuestionDomain.EXPRESSION_OF_IDEAS: "Expression of Ideas",
    QuestionDomain.STANDARD_ENGLISH_CONVENTIONS: "Standard English Conventions",
    QuestionDomain.ALGEBRA: "Algebra",
    QuestionDomain.ADVANCED_MATH: "Advanced Math",
    QuestionDomain.PROBLEM_SOLVING_DATA_ANALYSIS: "Problem-Solving and Data Analysis",
    QuestionDomain.GEOMETRY_TRIGONOMETRY: "Geometry and Trigonometry",
}


def _squash(text: str) -> str:
    """A domain spelling reduced to letters, so "Problem-Solving and Data Analysis",
    "problem_solving_data_analysis" and "Problem Solving & Data Analysis" all match."""
    return "".join(ch for ch in text.casefold().replace(" and ", " ") if ch.isalnum())


_DOMAIN_LOOKUP: dict[str, QuestionDomain] = {}
for _domain, _name in _DOMAIN_NAMES.items():
    _DOMAIN_LOOKUP[_squash(_domain.value)] = _domain
    _DOMAIN_LOOKUP[_squash(_name)] = _domain


class PaperImportError(Exception):
    """A file that fails validation (422). `errors` are plain sentences to show."""

    def __init__(self, message: str, errors: list[str]):
        super().__init__(message)
        self.message = message
        self.errors = errors[:MAX_ERRORS]


class PaperConflictError(Exception):
    """A write the paper's state forbids (409)."""


# === Reading a file ===


@dataclass
class QuestionIn:
    question_type: QuestionType
    question_text: str  # HTML
    passage: str | None  # HTML
    options: list[dict[str, str]] | None  # {"id", "text" (HTML), "image_note"}
    correct_answer: list[str]
    domain: QuestionDomain | None
    skill_tags: list[str] | None
    explanation: str | None  # HTML
    image_note: str | None


@dataclass
class ModuleIn:
    section: SATSection
    module: SATModule
    difficulty: ModuleDifficulty
    time_limit_minutes: int | None = None
    scale_min: int | None = None
    scale_max: int | None = None
    questions: list[QuestionIn] = field(default_factory=list)

    @property
    def slot(self) -> tuple[SATSection, SATModule, ModuleDifficulty]:
        return (self.section, self.module, self.difficulty)


def slot_label(section: SATSection, module: SATModule, difficulty: ModuleDifficulty) -> str:
    label = f"{SECTION_LABELS[section]} Module {1 if module == SATModule.MODULE_1 else 2}"
    return label if module == SATModule.MODULE_1 else f"{label} ({difficulty.value})"


def _escape(text: str) -> str:
    return text.replace("<", "&lt;").replace(">", "&gt;")


_MATH = re.compile(r"\\\(.+?\\\)|\\\[.+?\\\]", re.S)
# A closing tag or a line break marks HTML; "a < b and c > d" alone is prose
_HTML_MARK = re.compile(r"</[a-zA-Z][a-zA-Z0-9]*\s*>|<(?:br|hr)\s*/?>", re.I)


def _math_safe(text: str) -> str:
    """Inside \\( \\) and \\[ \\]: < and > as KaTeX's \\lt and \\gt, and no line breaks,
    so neither the HTML reading nor the <br> rule can reach into the math."""
    return _MATH.sub(
        lambda m: m.group(0).replace("<", r"\lt ").replace(">", r"\gt ").replace("\n", " "),
        text.replace("\r\n", "\n").replace("\r", "\n").strip(),
    )


def _is_html(text: str) -> bool:
    return _HTML_MARK.search(text) is not None


def to_html(text: str) -> str:
    """R11: a field with HTML tags is HTML already, cleaned to the allowed tags.
    Otherwise blank lines separate <p> paragraphs and a single newline is a <br>."""
    text = _math_safe(text)
    if _is_html(text):
        return clean_html(text)
    paragraphs = [p.strip("\n") for p in re.split(r"\n[ \t]*\n", _escape(text))]
    return "".join(f"<p>{p.replace(chr(10), '<br>')}</p>" for p in paragraphs if p.strip())


def _inline_html(text: str) -> str:
    """A choice's text: HTML cleaned, otherwise escaped with <br> for newlines (no <p>,
    which would add a paragraph margin inside the choice)."""
    text = _math_safe(text)
    if _is_html(text):
        return clean_html(text)
    return _escape(text).replace("\n", "<br>")


def _drop_nul(raw: Any) -> Any:
    """Postgres text can't hold U+0000, and no reader can see it: drop it everywhere."""
    if isinstance(raw, str):
        return raw.replace("\x00", "")
    if isinstance(raw, list):
        return [_drop_nul(item) for item in raw]
    if isinstance(raw, dict):
        return {_drop_nul(k): _drop_nul(v) for k, v in raw.items()}
    return raw


def image_placeholder(note: str) -> str:
    return f"[IMAGE: {_escape(note.strip())}]"


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _text(
    raw: dict[str, Any],
    key: str,
    where: str,
    errors: list[str],
    *,
    limit: int,
    required: bool = False,
) -> str | None:
    value = raw.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            errors.append(f"{where}: {key} is missing or empty.")
        return None
    if not isinstance(value, str):
        errors.append(f"{where}: {key} must be text.")
        return None
    if len(value) > limit:
        errors.append(f"{where}: {key} is {len(value)} characters; the limit is {limit}.")
        return None
    return value


def _read_answer(value: object, where: str, errors: list[str]) -> list[str]:
    items = value if isinstance(value, list) else [value]
    answers: list[str] = []
    for item in items:
        if isinstance(item, str):
            item = item.strip()
        elif _is_int(item) or isinstance(item, float):
            item = str(item)
        else:
            errors.append(f"{where}: correct_answer must be text or a list of text.")
            return []
        if len(item) > 100:
            errors.append(f"{where}: an answer in correct_answer is over 100 characters.")
            return []
        if item and item not in answers:
            answers.append(item)
    if not answers:
        errors.append(f"{where}: correct_answer is empty. Every question needs its answer.")
    elif len(answers) > 20:
        errors.append(f"{where}: correct_answer lists {len(answers)} forms; the limit is 20.")
    return answers


def _read_domain(
    value: object, section: SATSection, where: str, errors: list[str]
) -> QuestionDomain | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str) or len(value) > 50:
        errors.append(f"{where}: domain must be one of the domain values, up to 50 characters.")
        return None
    domain = _DOMAIN_LOOKUP.get(_squash(value))
    if domain is None:
        errors.append(
            f'{where}: domain "{value}" is not an SAT domain. Use one of: '
            + ", ".join(d.value for d in _DOMAIN_NAMES)
            + "."
        )
        return None
    if (domain in _READING_WRITING_DOMAINS) != (section == SATSection.READING_WRITING):
        errors.append(f'{where}: domain "{domain.value}" belongs to the other section.')
        return None
    return domain


def _read_skills(value: object, where: str, errors: list[str]) -> list[str] | None:
    if value is None:
        return None
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, list) or not all(isinstance(s, str) for s in items):
        errors.append(f"{where}: skill_tags must be a list of text.")
        return None
    skills = [s.strip() for s in items if s.strip()]
    if len(skills) > 10:
        errors.append(f"{where}: skill_tags has {len(skills)} entries; the limit is 10.")
        return None
    if any(len(s) > 100 for s in skills):
        errors.append(f"{where}: a skill tag is over 100 characters.")
        return None
    return skills or None


def _read_options(value: object, where: str, errors: list[str]) -> list[dict[str, str]] | None:
    if not isinstance(value, list):
        errors.append(f"{where}: a multiple-choice question needs a list of options.")
        return None
    if len(value) < 2:
        errors.append(f"{where}: a multiple-choice question needs at least 2 options.")
        return None
    if len(value) > 12:
        errors.append(f"{where}: {len(value)} options; the limit is 12.")
        return None
    options: list[dict[str, str]] = []
    seen: set[str] = set()
    for n, raw in enumerate(value, start=1):
        spot = f"{where}, option {n}"
        if not isinstance(raw, dict):
            errors.append(f'{spot}: write each option as {{"id": "A", "text": "..."}}.')
            return None
        option_id = raw.get("id")
        if not isinstance(option_id, str) or not _OPTION_ID.fullmatch(option_id):
            errors.append(f'{spot}: the id must be 1-4 letters or digits, such as "A".')
            return None
        if option_id in seen:
            errors.append(f'{where}: two options have the id "{option_id}".')
            return None
        seen.add(option_id)
        text = raw.get("text")
        if text is None:
            text = ""
        if not isinstance(text, str):
            errors.append(f"{spot}: text must be text.")
            return None
        if len(text) > 4000:
            errors.append(f"{spot}: text is {len(text)} characters; the limit is 4000.")
            return None
        note = _text(raw, "image_note", spot, errors, limit=500) or ""
        if not text.strip() and not note.strip():
            errors.append(f'{spot}: option "{option_id}" is empty. Give it text or an image_note.')
            return None
        options.append({"id": option_id, "text": text, "image_note": note})
    return options


def _read_question(
    raw: object, section: SATSection, where: str, errors: list[str]
) -> QuestionIn | None:
    if not isinstance(raw, dict):
        errors.append(f"{where}: each question must be an object.")
        return None
    before = len(errors)
    numbered = [k for k in _NUMBERING_KEYS if k in raw]
    if numbered:
        errors.append(
            f"{where}: remove {numbered[0]}. Questions in a module are not numbered: "
            "the order of the list is the numbering."
        )
    kind = raw.get("question_type")
    question_type: QuestionType | None = None
    if isinstance(kind, str):
        try:
            question_type = QuestionType(kind.strip().lower())
        except ValueError:
            pass
    if question_type is None:
        errors.append(
            f"{where}: question_type must be multiple_choice, multiple_choice_math or "
            "student_produced_response."
        )
    question_text = _text(raw, "question_text", where, errors, limit=20000, required=True)
    passage = _text(raw, "passage", where, errors, limit=40000)
    explanation = _text(raw, "explanation", where, errors, limit=10000)
    image_note = _text(raw, "image_note", where, errors, limit=500)
    answers = _read_answer(raw.get("correct_answer"), where, errors)
    domain = _read_domain(raw.get("domain"), section, where, errors)
    skills = _read_skills(raw.get("skill_tags"), where, errors)

    options: list[dict[str, str]] | None = None
    raw_options = raw.get("options")
    if question_type == QuestionType.STUDENT_PRODUCED_RESPONSE:
        if raw_options not in (None, []):
            errors.append(
                f"{where}: a student_produced_response (grid-in) question has no options."
            )
    elif question_type is not None:
        options = _read_options(raw_options, where, errors)
        if options is not None and answers:
            ids = {o["id"] for o in options}
            stray = [a for a in answers if a not in ids]
            if stray:
                errors.append(
                    f'{where}: correct_answer "{stray[0]}" is not one of the option ids '
                    f"({', '.join(o['id'] for o in options)})."
                )

    if len(errors) > before or question_type is None or question_text is None:
        return None
    return QuestionIn(
        question_type=question_type,
        question_text=to_html(question_text),
        passage=to_html(passage) if passage else None,
        options=([{**o, "text": _inline_html(o["text"])} for o in options] if options else None),
        correct_answer=answers,
        domain=domain,
        skill_tags=skills,
        explanation=to_html(explanation) if explanation else None,
        image_note=image_note.strip() if image_note else None,
    )


def _read_choice(
    value: object, choices: type[Enum], key: str, errors: list[str], where: str
) -> Any:
    if isinstance(value, str):
        try:
            return choices(value.strip().lower())
        except ValueError:
            pass
    allowed = ", ".join(c.value for c in choices)
    errors.append(f"{where}: {key} must be one of {allowed}.")
    return None


def read_module(raw: object, where: str = "", *, allow_empty: bool = False) -> ModuleIn | None:
    """One module (R9). Appends to nothing: raises PaperImportError on any problem,
    except that `allow_empty` returns None for a module with no questions."""
    errors: list[str] = []
    module_in = _read_module(_drop_nul(raw), where, errors, allow_empty=allow_empty)
    if errors:
        raise PaperImportError("The file has problems. Fix them and import again.", errors)
    return module_in


def read_question(raw: object, section: SATSection) -> QuestionIn:
    """One question from the editor (R13), under the same rules as an import."""
    errors: list[str] = []
    question = _read_question(_drop_nul(raw), section, "The question", errors)
    if errors or question is None:
        raise PaperImportError("The question has problems. Fix them and save again.", errors)
    return question


def _read_module(
    raw: object, where: str, errors: list[str], *, allow_empty: bool
) -> ModuleIn | None:
    prefix = f"{where}: " if where else ""
    if not isinstance(raw, dict):
        errors.append(f"{prefix}the module must be a JSON object with a questions list.")
        return None
    section = _read_choice(raw.get("section"), SATSection, "section", errors, where or "Module")
    module = _read_choice(raw.get("module"), SATModule, "module", errors, where or "Module")
    difficulty = _read_choice(
        raw.get("difficulty", "standard"),
        ModuleDifficulty,
        "difficulty",
        errors,
        where or "Module",
    )
    if module == SATModule.MODULE_1 and difficulty not in (None, ModuleDifficulty.STANDARD):
        errors.append(f"{prefix}Module 1 is always standard.")
    numbered = [k for k in _NUMBERING_KEYS if k in raw]
    if numbered:
        errors.append(f"{prefix}remove {numbered[0]}: modules are not numbered.")

    minutes = raw.get("time_limit_minutes")
    if minutes is not None and not (_is_int(minutes) and 1 <= minutes <= 180):
        errors.append(f"{prefix}time_limit_minutes must be a whole number from 1 to 180.")
    scale_min, scale_max = raw.get("scale_min"), raw.get("scale_max")
    if (scale_min is None) != (scale_max is None):
        errors.append(f"{prefix}give both scale_min and scale_max, or neither.")
    elif scale_min is not None:
        if not (
            isinstance(scale_min, int)
            and isinstance(scale_max, int)
            and _is_int(scale_min)
            and _is_int(scale_max)
            and 0 <= scale_min < scale_max <= 1600
        ):
            errors.append(
                f"{prefix}scale_min and scale_max must be whole numbers from 0 to 1600, "
                "with scale_min below scale_max."
            )

    questions = raw.get("questions")
    if not isinstance(questions, list):
        errors.append(f"{prefix}questions must be a list.")
        return None
    if not questions:
        if not allow_empty:
            errors.append(f"{prefix}the module has no questions.")
        return None
    if len(questions) > MAX_QUESTIONS:
        errors.append(f"{prefix}{len(questions)} questions; a paper holds at most {MAX_QUESTIONS}.")
        return None
    if section is None or module is None or difficulty is None:
        return None

    read: list[QuestionIn] = []
    for n, raw_question in enumerate(questions, start=1):
        question = _read_question(raw_question, section, f"{prefix}Question {n}".lstrip(), errors)
        if question is not None:
            read.append(question)
        if len(errors) >= MAX_ERRORS:
            break
    return ModuleIn(
        section=section,
        module=module,
        difficulty=difficulty,
        time_limit_minutes=minutes if _is_int(minutes) else None,
        scale_min=scale_min if _is_int(scale_min) else None,
        scale_max=scale_max if _is_int(scale_max) else None,
        questions=read,
    )


def read_paper(raw: object) -> tuple[int | None, list[ModuleIn]]:
    """A whole-paper file (R10, Appendix B): `{"break_minutes"?, "modules": [...]}`.
    Modules with an empty questions list are left out."""
    errors: list[str] = []
    raw = _drop_nul(raw)
    if not isinstance(raw, dict):
        raise PaperImportError(
            "The file must be a JSON object.", ['Write it as {"modules": [ ... ]}.']
        )
    if "questions" in raw:
        raise PaperImportError(
            "This site builds papers module by module.",
            [
                'The file has a flat "questions" list. Put the questions in "modules", '
                "one object per module, or import each module into its slot.",
            ],
        )
    break_minutes = raw.get("break_minutes")
    if break_minutes is not None and not (_is_int(break_minutes) and 0 <= break_minutes <= 60):
        errors.append("break_minutes must be a whole number from 0 to 60.")
    modules = raw.get("modules")
    if not isinstance(modules, list) or not modules:
        raise PaperImportError(
            "The file has no modules.", ['Write the modules in a "modules" list.']
        )
    if len(modules) > MAX_MODULES:
        raise PaperImportError(
            "Too many modules.",
            [f"The file has {len(modules)} modules; the limit is {MAX_MODULES}."],
        )

    read: list[ModuleIn] = []
    seen: set[tuple[SATSection, SATModule, ModuleDifficulty]] = set()
    for n, raw_module in enumerate(modules, start=1):
        where = f"Module {n} in the file"
        if isinstance(raw_module, dict):
            try:
                where = slot_label(
                    SATSection(str(raw_module.get("section", "")).lower()),
                    SATModule(str(raw_module.get("module", "")).lower()),
                    ModuleDifficulty(str(raw_module.get("difficulty", "standard")).lower()),
                )
            except ValueError:
                pass
        module_in = _read_module(raw_module, where, errors, allow_empty=True)
        if module_in is None:
            continue
        if module_in.slot in seen:
            errors.append(f"{where} appears twice in the file.")
            continue
        seen.add(module_in.slot)
        read.append(module_in)
        if len(errors) >= MAX_ERRORS:
            break
    if not errors and not read:
        errors.append("Every module in the file is empty.")
    if not errors:
        total = sum(len(m.questions) for m in read)
        if total > MAX_QUESTIONS:
            errors.append(f"The file has {total} questions; a paper holds at most {MAX_QUESTIONS}.")
        for section in SECTION_ORDER:
            slots = [(m.module, m.difficulty) for m in read if m.section == section]
            route = classify_section(slots)
            if route.state not in ("complete", "empty"):
                errors.append(
                    f"{SECTION_LABELS[section]}: a whole-paper file needs a complete route "
                    "(Module 1 with an easier and a harder Module 2, or with a standard "
                    f"Module 2). {route.note}"
                )
    if errors:
        raise PaperImportError("The file has problems. Fix them and import again.", errors)
    return break_minutes, read


# === The paper in the database ===


def _slot_key(m: TestModule) -> tuple[int, int, int, int]:
    return (
        SECTION_ORDER.index(m.section),
        _MODULE_ORDER.index(m.module),
        _DIFFICULTY_ORDER.index(m.difficulty),
        m.id or 0,
    )


async def load_modules(db: AsyncSession, test_id: int) -> list[TestModule]:
    """The paper's modules with their questions and passages, in slot order."""
    result = await db.execute(
        select(TestModule)
        .where(TestModule.test_id == test_id)
        .options(selectinload(TestModule.questions).selectinload(Question.passage))
        .execution_options(populate_existing=True)
    )
    return sorted(result.scalars().all(), key=_slot_key)


async def lock_mock(db: AsyncSession, test_id: int) -> Test | None:
    return (
        await db.execute(select(Test).where(Test.id == test_id).with_for_update())
    ).scalar_one_or_none()


async def is_entered(db: AsyncSession, test_id: int) -> bool:
    """Whether anyone, staff included, has entered or started this paper."""
    for model in (TestAttempt, MockEntry):
        count = await db.scalar(
            select(func.count()).select_from(model).where(model.test_id == test_id)
        )
        if count:
            return True
    return False


async def refuse_if_entered(db: AsyncSession, test: Test) -> None:
    if await is_entered(db, test.id):
        raise PaperConflictError(
            "Someone has entered this paper, so its modules can no longer change. "
            "Duplicate it to build a corrected paper."
        )


def section_routes(
    slots: Iterable[tuple[SATSection, SATModule, ModuleDifficulty]],
) -> dict[SATSection, SectionRoute]:
    slots = list(slots)
    return {
        section: classify_section([(m, d) for s, m, d in slots if s == section])
        for section in SECTION_ORDER
    }


def refuse_breaking_open_paper(
    test: Test,
    slots_after: Sequence[tuple[SATSection, SATModule, ModuleDifficulty]],
    *,
    questions_after: int | None = None,
) -> None:
    """R9: on an open paper, no write may block a route or empty the paper."""
    if test.mock_status != MOCK_OPEN:
        return
    if not slots_after:
        raise PaperConflictError("This paper is open, so it can't be left without modules.")
    if questions_after == 0:
        raise PaperConflictError("This paper is open, so it can't be left without questions.")
    for section, route in section_routes(slots_after).items():
        if route.state == "blocked":
            raise PaperConflictError(
                f"This paper is open, and the change would block the "
                f"{SECTION_LABELS[section]} route: {route.note}"
            )


def effective_break(test: Test) -> int:
    return DEFAULT_BREAK_MINUTES if test.break_minutes is None else test.break_minutes


def finish_paper(test: Test, modules: Sequence[TestModule]) -> None:
    """After any slot write: modules in slot order, and the paper's length (R17)."""
    for index, m in enumerate(sorted(modules, key=_slot_key)):
        m.order_index = index
    test.time_limit_minutes = paper_minutes(modules, effective_break(test)) if modules else None


def word_count(html: str) -> int:
    return len(re.sub(r"<[^>]+>", " ", html).split())


async def write_module(
    db: AsyncSession, test: Test, modules: list[TestModule], module_in: ModuleIn
) -> tuple[TestModule, bool]:
    """Replace one slot in place (R9). `modules` is the paper, updated in place.

    Returns the module and whether the slot held questions before.
    """
    module = next(
        (m for m in modules if (m.section, m.module, m.difficulty) == module_in.slot),
        None,
    )
    if module is None:
        module = TestModule(
            test_id=test.id,
            section=module_in.section,
            module=module_in.module,
            difficulty=module_in.difficulty,
            time_limit_minutes=module_in.time_limit_minutes or DEFAULT_MINUTES[module_in.section],
            order_index=len(modules),
            scale_min=module_in.scale_min,
            scale_max=module_in.scale_max,
        )
        module.questions = []
        db.add(module)
        modules.append(module)
        await db.flush()
    else:
        if module_in.time_limit_minutes is not None:
            module.time_limit_minutes = module_in.time_limit_minutes
        if module_in.scale_min is not None:
            module.scale_min, module.scale_max = module_in.scale_min, module_in.scale_max

    old = sorted(module.questions, key=lambda q: (q.question_number, q.id))
    replaced = bool(old)
    old_passages: list[Passage] = []
    for q in old:
        if q.passage is not None and q.passage not in old_passages:
            old_passages.append(q.passage)
    # A library passage other modules also use is never rewritten or deleted
    if old_passages:
        shared = set(
            (
                await db.execute(
                    select(Question.passage_id)
                    .where(Question.passage_id.in_([p.id for p in old_passages]))
                    .where(Question.module_id != module.id)
                    .distinct()
                )
            ).scalars()
        )
        old_passages = [p for p in old_passages if p.id not in shared]

    # Leftover questions go first, then the kept rows are parked out of the way
    keep, extras = old[: len(module_in.questions)], old[len(module_in.questions) :]
    for q in extras:
        module.questions.remove(q)
    await db.flush()
    for n, q in enumerate(keep):
        q.question_number = _PARK + n
    await db.flush()

    # A question keeps its own passage first, so the passage's figures stay at its position
    passages: dict[str, Passage] = {}
    spare = list(old_passages)
    for n, q_in in enumerate(module_in.questions[: len(keep)]):
        own = keep[n].passage
        if q_in.passage and q_in.passage not in passages and own is not None and own in spare:
            spare.remove(own)
            passages[q_in.passage] = own
    for n, q_in in enumerate(module_in.questions):
        question = keep[n] if n < len(keep) else None
        if question is None:
            question = Question(question_number=n + 1)
            module.questions.append(question)
        _fill(question, q_in, n + 1)

        passage = None
        if q_in.passage:
            passage = passages.get(q_in.passage)
            if passage is None:
                passage = spare.pop(0) if spare else Passage(content=q_in.passage)
                passages[q_in.passage] = passage
            passage.content = q_in.passage
            passage.word_count = word_count(q_in.passage)
        question.passage = passage
    await db.flush()

    await delete_unused_passages(db, spare)
    return module, replaced


async def delete_unused_passages(db: AsyncSession, passages: Iterable[Passage]) -> None:
    for passage in passages:
        if passage.id is None:
            continue
        used = await db.scalar(
            select(func.count()).select_from(Question).where(Question.passage_id == passage.id)
        )
        if not used:
            await db.delete(passage)
    await db.flush()


async def delete_module(db: AsyncSession, modules: list[TestModule], module: TestModule) -> None:
    """Delete one slot with its questions, and the passages only it used."""
    passages = {q.passage for q in module.questions if q.passage is not None}
    if passages:
        shared = set(
            (
                await db.execute(
                    select(Question.passage_id)
                    .where(Question.passage_id.in_([p.id for p in passages]))
                    .where(Question.module_id != module.id)
                    .distinct()
                )
            ).scalars()
        )
        passages = {p for p in passages if p.id not in shared}
    modules.remove(module)
    await db.delete(module)
    await db.flush()
    await delete_unused_passages(db, passages)


def question_text_with_note(question: Question, q_in: QuestionIn) -> str:
    """The question's HTML, led by an [IMAGE: note] placeholder while it has no picture."""
    if q_in.image_note and not question.question_image_url:
        return f"<p>{image_placeholder(q_in.image_note)}</p>{q_in.question_text}"
    return q_in.question_text


def option_images(question: Question, q_in: QuestionIn) -> list[dict[str, Any]] | None:
    """The new choices, each keeping the picture of the old choice with the same id."""
    if not q_in.options:
        return None
    old_images = {str(o.get("id")): o for o in (question.options or []) if isinstance(o, dict)}
    options = []
    for o in q_in.options:
        carried = old_images.get(o["id"], {})
        image_url = carried.get("image_url")
        option_text = o["text"]
        if o["image_note"] and not image_url:
            placeholder = image_placeholder(o["image_note"])
            option_text = f"{option_text} {placeholder}" if option_text else placeholder
        option: dict[str, Any] = {"id": o["id"], "text": option_text, "image_url": image_url}
        if image_url and carried.get("image_alt"):
            option["image_alt"] = carried["image_alt"]
        options.append(option)
    return options


def _fill(question: Question, q_in: QuestionIn, number: int) -> None:
    """Write one imported question over a row, keeping the row's figures."""
    question.question_number = number
    question.question_type = q_in.question_type
    question.question_text = question_text_with_note(question, q_in)
    question.options = option_images(question, q_in)
    question.correct_answer = q_in.correct_answer
    question.explanation = q_in.explanation
    question.domain = q_in.domain
    question.skill_tags = q_in.skill_tags
    question.table_data = None
    question.answer_constraints = None
    question.times_answered = 0
    question.times_correct = 0


# === The board ===


def paper_state(test: Test, modules: Sequence[TestModule], entered: bool) -> dict[str, Any]:
    """What the six-slot board shows (R8). `modules` must have questions loaded."""
    modules = sorted(modules, key=_slot_key)
    by_slot = {(m.section, m.module, m.difficulty): m for m in modules}
    total_questions = sum(len(m.questions) for m in modules)
    blocks: list[str] = []
    notes: list[str] = []
    sections = []
    for section in SECTION_ORDER:
        label = SECTION_LABELS[section]
        in_section = [m for m in modules if m.section == section]
        route = classify_section([(m.module, m.difficulty) for m in in_section])
        if route.state == "blocked":
            blocks.append(f"{label}: {route.note}")
        elif route.state == "partial":
            notes.append(f"{label}: {route.note}")

        wanted = list(BOARD_SLOTS)
        if (section, SATModule.MODULE_2, ModuleDifficulty.STANDARD) in by_slot:
            wanted.append((SATModule.MODULE_2, ModuleDifficulty.STANDARD))
        strays = [m for m in in_section if (m.module, m.difficulty) not in wanted]
        slots = []
        for module_name, difficulty in wanted:
            m = by_slot.get((section, module_name, difficulty))
            slots.append(_slot(section, module_name, difficulty, m, stray=False))
        for m in strays:
            slots.append(_slot(section, m.module, m.difficulty, m, stray=True))
        for m in in_section:
            if not m.questions:
                blocks.append(
                    f"{slot_label(section, m.module, m.difficulty)} has no questions. "
                    "Import it or delete it."
                )
        sections.append(
            {
                "section": section.value,
                "label": label,
                "route": {"state": route.state, "note": route.note},
                "slots": slots,
            }
        )
    if not total_questions:
        blocks.append("The paper has no questions yet.")
    return {
        "test_id": test.id,
        "is_mock": bool(test.is_mock),
        "mock_status": test.mock_status,
        "entered": entered,
        "break_minutes": test.break_minutes,
        "total_minutes": paper_minutes(modules, effective_break(test)) if modules else None,
        "total_questions": total_questions,
        "max_questions": MAX_QUESTIONS,
        "launchable": not blocks,
        "blocks": blocks,
        "notes": notes,
        "sections": sections,
    }


def _slot(
    section: SATSection,
    module_name: SATModule,
    difficulty: ModuleDifficulty,
    m: TestModule | None,
    *,
    stray: bool,
) -> dict[str, Any]:
    return {
        "section": section.value,
        "module": module_name.value,
        "difficulty": difficulty.value,
        "module_id": m.id if m else None,
        "question_count": len(m.questions) if m else 0,
        "time_limit_minutes": m.time_limit_minutes if m else None,
        "default_minutes": DEFAULT_MINUTES[section],
        "scale_min": m.scale_min if m else None,
        "scale_max": m.scale_max if m else None,
        "optional": (module_name, difficulty) == (SATModule.MODULE_2, ModuleDifficulty.STANDARD),
        "stray": stray,
    }
