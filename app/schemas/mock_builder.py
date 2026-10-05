"""Schemas for the mock paper builder (mock-test-prompt.md R6, R8-R10)."""

from typing import Literal

from pydantic import Field, field_validator

from app.schemas.base import BaseSchema


class MockCreate(BaseSchema):
    """R6: the create dialog. There is no duration: the imported paper sets it."""

    title: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=5000)
    calculator_allowed: bool = True
    review_on_submit: bool = False
    require_queue: bool = True
    require_call: bool = False

    @field_validator("title")
    @classmethod
    def _title(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Give the paper a title.")
        return value


class MockDuplicate(BaseSchema):
    """R14: the copy's title; empty means the original's title plus " (copy)"."""

    title: str | None = Field(default=None, max_length=200)

    @field_validator("title")
    @classmethod
    def _title(cls, value: str | None) -> str | None:
        value = value.strip() if value else None
        return value or None


class RouteInfo(BaseSchema):
    state: Literal["complete", "partial", "blocked", "empty"]
    note: str


class PaperSlot(BaseSchema):
    section: str
    module: str
    difficulty: str
    module_id: int | None
    question_count: int
    time_limit_minutes: int | None
    default_minutes: int
    scale_min: int | None
    scale_max: int | None
    optional: bool
    stray: bool


class PaperSection(BaseSchema):
    section: str
    label: str
    route: RouteInfo
    slots: list[PaperSlot]


class PaperState(BaseSchema):
    test_id: int
    is_mock: bool
    mock_status: str | None
    # Shape freeze (R13): someone entered, so no import, add or delete
    entered: bool
    # Content freeze: closed or a student started, so no edits or pictures either
    content_frozen: bool = False
    content_frozen_reason: str | None = None
    figure_count: int = 0
    max_figures: int = 80
    break_minutes: int | None
    total_minutes: int | None
    total_questions: int
    max_questions: int
    launchable: bool
    blocks: list[str]
    notes: list[str]
    sections: list[PaperSection]


class ImportPrompt(BaseSchema):
    prompt: str
    lead: str


class ModuleImportResult(BaseSchema):
    module_id: int
    questions_created: int
    replaced: bool
    paper: PaperState


class PaperImportResult(BaseSchema):
    questions_created: int
    modules_created: int
    replaced: bool
