"""Schemas for the exam page of a mock sitting (mock-test-prompt.md R17, R18, R21, R22).

The page never sees a question id. It speaks in positions, 1..N across the whole
sitting: a module's questions number on from the modules already marked.
"""

import re
from datetime import datetime
from typing import Literal

from pydantic import Field, field_validator

from app.models.enums import QuestionType
from app.schemas.base import BaseSchema
from app.schemas.mock_queue import EntryStatus

SAVE_KEYS_MAX = 200
SAVE_VALUE_MAX = 100
# ASCII digits only: \d would take any script's digits
_POSITION = re.compile(r"[0-9]{1,3}")

PaperPhase = Literal["not_started", "module", "break", "finished"]


class StudentOption(BaseSchema):
    id: str
    text: str
    image_url: str | None


class StudentFigure(BaseSchema):
    url: str
    alt: str | None
    caption: str | None


class StudentPassage(BaseSchema):
    title: str | None
    content: str
    figures: list[StudentFigure]


class StudentQuestion(BaseSchema):
    """A question as the student sits it: no id, key, explanation, difficulty or tags."""

    position: int
    # 1..M within the module
    number: int
    type: QuestionType
    text: str
    image_url: str | None
    image_alt: str | None
    # None for a grid-in
    options: list[StudentOption] | None
    passage: StudentPassage | None


class MockModuleInfo(BaseSchema):
    section: Literal["reading_writing", "math"]
    number: Literal[1, 2]
    # "Section 1, Module 2: Reading and Writing"
    label: str
    # With the extension's share, rounded up
    minutes: int
    question_count: int
    first_position: int
    calculator: bool
    has_grid_in: bool


class MockPaper(BaseSchema):
    """The exam page: GET /paper, and the answer to a hand-in or the end of the break."""

    status: EntryStatus
    phase: PaperPhase
    server_now: datetime
    # On whichever clock runs now: the module's, the break's, else the paper's
    remaining_seconds: int
    deadline_at: datetime | None
    module_deadline_at: datetime | None
    on_break_until: datetime | None
    # Modules marked so far; a save or hand-in sends it back
    step: int
    module_count: int
    display_id: str
    student_name: str
    review_on_submit: bool
    # Only during a module
    module: MockModuleInfo | None = None
    questions: list[StudentQuestion] | None = None
    # The open module's saved answers, by position
    answers: dict[str, str] = Field(default_factory=dict)
    # Only during the break: the module that opens next
    next_label: str | None = None
    # Only once finished
    total_score: int | None = None
    reading_writing_score: int | None = None
    math_score: int | None = None
    attempt_id: int | None = None


class MockSave(BaseSchema):
    """The open module's answers, by position. The whole module each time: a position
    left out is cleared."""

    step: int = Field(ge=0)
    answers: dict[str, str]

    @field_validator("answers")
    @classmethod
    def _answers(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > SAVE_KEYS_MAX:
            raise ValueError(f"At most {SAVE_KEYS_MAX} answers at a time.")
        for key, answer in value.items():
            if not _POSITION.fullmatch(key):
                raise ValueError("Answers are keyed by question position.")
            if len(answer) > SAVE_VALUE_MAX:
                raise ValueError(f"An answer can be at most {SAVE_VALUE_MAX} characters.")
        return value


class MockSaveResponse(BaseSchema):
    saved_at: datetime
    remaining_seconds: int
    server_time: datetime
