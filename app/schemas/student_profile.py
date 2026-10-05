"""Schemas for the student's own profile and the marketing area."""

from datetime import date, datetime
from typing import Annotated

from pydantic import AfterValidator, Field, StringConstraints, field_validator, model_validator
from pydantic_core import PydanticCustomError

from app.core.phone import OptionalPhoneNumber
from app.models.student_profile import LeadSource, MarketingStatus
from app.schemas.base import BaseSchema, PaginatedResponse
from app.schemas.classes import MarketingClass, MarketingEvaluation
from app.schemas.referral import UTCDateTime


def _dedupe(names: list[str]) -> list[str]:
    """Drop repeats case-insensitively, keeping the first spelling."""
    seen: set[str] = set()
    unique = []
    for name in names:
        if name.casefold() not in seen:
            seen.add(name.casefold())
            unique.append(name)
    return unique


def _blank_to_none(value: str | None) -> str | None:
    return value or None


def _optional_text(max_length: int):
    return Annotated[
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=max_length)] | None,
        AfterValidator(_blank_to_none),
    ]


Goal = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
TargetScore = Annotated[int, Field(ge=400, le=1600, multiple_of=10)]
University = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Universities = Annotated[
    list[University], Field(min_length=1, max_length=5), AfterValidator(_dedupe)
]
# Optional free text: blank is stored as null
OptionalGoal = _optional_text(500)
ParentsGoals = _optional_text(1000)
MarketingNotes = _optional_text(5000)


# ===== The student's own profile =====


class StudentProfileResponse(BaseSchema):
    phone: str | None = None  # the user's own phone (users.phone)
    father_phone: str | None = None
    mother_phone: str | None = None
    goal: str | None = None
    target_score: int | None = None
    university_preferences: list[str] = Field(default_factory=list)
    parents_goals: str | None = None
    lead_source: str | None = None
    completed_at: datetime | None = None
    is_complete: bool = False


class StudentProfileUpdate(BaseSchema):
    """The "Complete your profile" form. Saving it marks the profile complete."""

    # Required when the account has no phone yet (checked in the endpoint)
    phone: OptionalPhoneNumber = None
    father_phone: OptionalPhoneNumber = None
    mother_phone: OptionalPhoneNumber = None
    goal: Goal
    target_score: TargetScore
    university_preferences: Universities
    parents_goals: ParentsGoals = None
    lead_source: LeadSource | None = None

    @model_validator(mode="after")
    def _one_parent_phone(self) -> "StudentProfileUpdate":
        if not self.father_phone and not self.mother_phone:
            raise PydanticCustomError(
                "parent_phone_required", "Enter at least one parent's phone number"
            )
        return self


# ===== Marketing =====


class MarketingStudentListItem(BaseSchema):
    id: int
    full_name: str | None = None
    email: str
    phone: str | None = None
    father_phone: str | None = None
    mother_phone: str | None = None
    goal: str | None = None
    target_score: int | None = None
    university_preferences: list[str] = Field(default_factory=list)
    lead_source: str | None = None
    marketing_status: str = "new"
    profile_completed: bool = False
    best_score: int | None = None
    attempts_count: int = 0
    last_contacted_at: datetime | None = None
    created_at: datetime


class MarketingStudentListResponse(PaginatedResponse):
    items: list[MarketingStudentListItem]


class MarketingAttempt(BaseSchema):
    id: int
    test_title: str
    total_score: int | None = None
    reading_writing_score: int | None = None
    math_score: int | None = None
    status: str
    completed_at: datetime | None = None


class MarketingReferral(BaseSchema):
    tg_username: str | None = None
    invites_counted: int = 0
    status: str | None = None


class MarketingStudentDetail(MarketingStudentListItem):
    parents_goals: str | None = None
    marketing_notes: str | None = None
    completed_at: datetime | None = None
    profile_updated_at: datetime | None = None
    updated_by_name: str | None = None
    attempts: list[MarketingAttempt] = Field(default_factory=list)
    referral: MarketingReferral | None = None
    # The student's classes and every evaluation their teachers wrote (shown or not)
    classes: list[MarketingClass] = Field(default_factory=list)
    evaluations: list[MarketingEvaluation] = Field(default_factory=list)


class MarketingStudentUpdate(BaseSchema):
    """A partial edit by the marketing team: no field is required."""

    phone: OptionalPhoneNumber = None
    father_phone: OptionalPhoneNumber = None
    mother_phone: OptionalPhoneNumber = None
    goal: OptionalGoal = None
    target_score: TargetScore | None = None
    university_preferences: (
        Annotated[list[University], Field(max_length=5), AfterValidator(_dedupe)] | None
    ) = None
    parents_goals: ParentsGoals = None
    lead_source: LeadSource | None = None
    marketing_status: MarketingStatus | None = None
    marketing_notes: MarketingNotes = None
    last_contacted_at: UTCDateTime | None = None

    @field_validator("university_preferences")
    @classmethod
    def _none_is_empty(cls, value: list[str] | None) -> list[str]:
        return value or []

    @model_validator(mode="after")
    def _status_not_null(self) -> "MarketingStudentUpdate":
        if "marketing_status" in self.model_fields_set and self.marketing_status is None:
            raise PydanticCustomError("status_required", "Choose a status")
        return self


# ===== Marketing overview =====


class StatusCount(BaseSchema):
    status: str
    count: int


class LabelCount(BaseSchema):
    label: str
    count: int


class UniversityCount(BaseSchema):
    name: str
    count: int


class LeadSourceCount(BaseSchema):
    source: str
    count: int


class WeekCount(BaseSchema):
    week_start: date
    count: int


class MarketingOverview(BaseSchema):
    total_students: int
    profiles_completed: int
    completion_rate: float
    new_students_7d: int
    students_with_attempts: int
    avg_target_score: int | None = None
    status_funnel: list[StatusCount]
    target_buckets: list[LabelCount]
    top_universities: list[UniversityCount]
    lead_sources: list[LeadSourceCount]
    signups_by_week: list[WeekCount]
