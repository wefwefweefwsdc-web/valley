"""
Schemas for classes: lessons, attendance, assignments and grading, evaluations, and the
student's own view. None of them carries a phone number (only the marketing area shows those).
"""

from datetime import datetime
from typing import Annotated

from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    StringConstraints,
    model_validator,
)

from app.models.classes import (
    AssignmentCategory,
    AssignmentType,
    AttendanceStatus,
    LessonStatus,
    SubmissionStatus,
)
from app.schemas.base import BaseSchema
from app.schemas.referral import UTCDateTime


def _blank_to_none(value: str | None) -> str | None:
    return value or None


def _optional_text(max_length: int):
    """Optional free text: stripped, and blank is stored as null."""
    return Annotated[
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=max_length)] | None,
        AfterValidator(_blank_to_none),
    ]


def _required_text(max_length: int):
    return Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=max_length)
    ]


# http(s) links only, so a stored link can't run script when clicked
Url = Annotated[
    Annotated[
        str,
        StringConstraints(strip_whitespace=True, max_length=500, pattern=r"^((?i:https?)://\S+)?$"),
    ]
    | None,
    AfterValidator(_blank_to_none),
]
Name = _required_text(255)
ShortText = _optional_text(255)
LongText = _optional_text(5000)
PeriodLabel = _required_text(50)
Rating = Annotated[int, Field(ge=1, le=5)]
PredictedScore = Annotated[int, Field(ge=400, le=1600, multiple_of=10)]
GradingWeights = dict[AssignmentCategory, Annotated[float, Field(ge=0, le=100)]]
StudentIds = Annotated[list[int], Field(min_length=1, max_length=200)]


def _dates_in_order(start: datetime | None, end: datetime | None) -> None:
    if start and end and end < start:
        raise ValueError("end_date must be on or after start_date")


# ===== Classes =====


class TeacherRef(BaseSchema):
    id: int
    full_name: str | None = None


class UserBrief(BaseSchema):
    """A teacher or student picked from a list: no phone, ever."""

    id: int
    full_name: str | None = None
    email: str


class ClassSummary(BaseSchema):
    id: int
    name: str
    description: str | None = None
    schedule: str | None = None
    start_date: UTCDateTime | None = None
    end_date: UTCDateTime | None = None
    is_active: bool
    teacher: TeacherRef | None = None
    student_count: int = 0
    next_lesson_at: UTCDateTime | None = None
    created_at: UTCDateTime


class ClassStudentItem(BaseSchema):
    id: int
    full_name: str | None = None
    email: str
    enrolled_at: UTCDateTime


class ClassDetail(ClassSummary):
    grading_weights: dict[str, float]  # effective: the defaults merged with the class's own
    students: list[ClassStudentItem] = Field(default_factory=list)


class ClassCreate(BaseModel):
    name: Name
    description: LongText = None
    schedule: ShortText = None
    start_date: UTCDateTime | None = None
    end_date: UTCDateTime | None = None
    teacher_id: int | None = None  # admins only; a teacher always owns what they create
    grading_weights: GradingWeights | None = None

    @model_validator(mode="after")
    def _check_dates(self) -> "ClassCreate":
        _dates_in_order(self.start_date, self.end_date)
        return self


class ClassUpdate(BaseModel):
    name: Name | None = None
    description: LongText = None
    schedule: ShortText = None
    start_date: UTCDateTime | None = None
    end_date: UTCDateTime | None = None
    teacher_id: int | None = None  # admins only
    grading_weights: GradingWeights | None = None  # null resets to the defaults
    is_active: bool | None = None

    @model_validator(mode="after")
    def _check(self) -> "ClassUpdate":
        for field in ("name", "is_active"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} can't be null")
        _dates_in_order(self.start_date, self.end_date)
        return self


class StudentIdsPayload(BaseModel):
    student_ids: StudentIds


# ===== Lessons and attendance =====


class AttendanceCounts(BaseSchema):
    present: int = 0
    absent: int = 0
    late: int = 0
    excused: int = 0
    unmarked: int = 0


class LessonResponse(BaseSchema):
    id: int
    title: str
    topic: str | None = None
    starts_at: UTCDateTime
    duration_minutes: int
    status: LessonStatus
    notes: str | None = None
    materials_url: str | None = None
    attendance: AttendanceCounts = Field(default_factory=AttendanceCounts)


class LessonCreate(BaseModel):
    title: Name
    topic: ShortText = None
    starts_at: UTCDateTime
    duration_minutes: int = Field(default=90, ge=1, le=600)
    status: LessonStatus = "scheduled"
    notes: LongText = None
    materials_url: Url = None


class LessonUpdate(BaseModel):
    title: Name | None = None
    topic: ShortText = None
    starts_at: UTCDateTime | None = None
    duration_minutes: int | None = Field(default=None, ge=1, le=600)
    status: LessonStatus | None = None
    notes: LongText = None
    materials_url: Url = None

    @model_validator(mode="after")
    def _required_not_null(self) -> "LessonUpdate":
        for field in ("title", "starts_at", "duration_minutes", "status"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} can't be null")
        return self


class AttendanceRecord(BaseModel):
    student_id: int
    status: AttendanceStatus | None  # null clears the mark
    note: Annotated[str | None, AfterValidator(_blank_to_none), Field(max_length=500)] = None


class AttendanceUpdate(BaseModel):
    records: list[AttendanceRecord] = Field(max_length=500)

    @model_validator(mode="after")
    def _one_record_per_student(self) -> "AttendanceUpdate":
        ids = [record.student_id for record in self.records]
        if len(ids) != len(set(ids)):
            raise ValueError("Each student can appear only once")
        return self


class AttendanceRow(BaseSchema):
    student_id: int
    full_name: str | None = None
    status: AttendanceStatus | None = None
    note: str | None = None


# ===== Assignments and grading =====


class AssignmentStats(BaseSchema):
    submitted: int = 0
    graded: int = 0
    missing: int = 0
    pending: int = 0
    average_pct: float | None = None


class AssignmentResponse(BaseSchema):
    id: int
    title: str
    description: str | None = None
    category: AssignmentCategory
    assignment_type: AssignmentType
    max_score: float
    due_date: UTCDateTime | None = None
    allow_late_submission: bool
    is_published: bool
    test_id: int | None = None
    test_title: str | None = None
    course_topic_id: int | None = None
    course_topic_title: str | None = None
    lesson_id: int | None = None
    created_at: UTCDateTime
    stats: AssignmentStats = Field(default_factory=AssignmentStats)


class AssignmentCreate(BaseModel):
    title: Name
    description: LongText = None
    category: AssignmentCategory = "homework"
    assignment_type: AssignmentType
    max_score: float | None = Field(default=None, gt=0, le=10000)  # default: 1600 for a test
    due_date: UTCDateTime | None = None
    allow_late_submission: bool = True
    is_published: bool = True
    test_id: int | None = None
    course_topic_id: int | None = None
    lesson_id: int | None = None


class AssignmentUpdate(BaseModel):
    title: Name | None = None
    description: LongText = None
    category: AssignmentCategory | None = None
    assignment_type: AssignmentType | None = None
    max_score: float | None = Field(default=None, gt=0, le=10000)
    due_date: UTCDateTime | None = None
    allow_late_submission: bool | None = None
    is_published: bool | None = None
    test_id: int | None = None
    course_topic_id: int | None = None
    lesson_id: int | None = None

    @model_validator(mode="after")
    def _required_not_null(self) -> "AssignmentUpdate":
        for field in (
            "title",
            "category",
            "assignment_type",
            "max_score",
            "allow_late_submission",
            "is_published",
        ):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} can't be null")
        return self


class SubmissionRow(BaseSchema):
    student_id: int
    full_name: str | None = None
    status: SubmissionStatus
    submitted_at: UTCDateTime | None = None
    is_late: bool = False
    grade: float | None = None
    feedback: str | None = None
    content: str | None = None
    attachment_url: str | None = None
    test_attempt_id: int | None = None


class GradeEntry(BaseModel):
    student_id: int
    grade: float | None = Field(default=None, ge=0)  # null: feedback without a mark
    feedback: LongText = None  # left out: keep the current feedback


class GradesUpdate(BaseModel):
    grades: list[GradeEntry] = Field(max_length=500)

    @model_validator(mode="after")
    def _one_entry_per_student(self) -> "GradesUpdate":
        ids = [entry.student_id for entry in self.grades]
        if len(ids) != len(set(ids)):
            raise ValueError("Each student can appear only once")
        return self


class SyncResult(BaseSchema):
    updated: int


class CourseOption(BaseSchema):
    """A published course or one of its topics, for linking course homework."""

    id: int
    title: str


class TopicOption(CourseOption):
    """A topic of a published course; homework can only be done once its pool has questions."""

    pool_count: int


class GradebookAssignment(BaseSchema):
    id: int
    title: str
    category: AssignmentCategory
    max_score: float
    due_date: UTCDateTime | None = None


class GradebookCell(BaseSchema):
    grade: float | None = None
    status: SubmissionStatus
    is_late: bool = False


class GradebookStudent(BaseSchema):
    student_id: int
    full_name: str | None = None
    cells: dict[str, GradebookCell]  # keyed by assignment id
    category_averages: dict[str, float]  # only categories with data
    overall: float | None = None
    attendance_rate: float | None = None
    missing_count: int = 0


class GradebookResponse(BaseSchema):
    weights: dict[str, float]
    assignments: list[GradebookAssignment]
    students: list[GradebookStudent]


# ===== Evaluations =====


class EvaluationFields(BaseModel):
    attendance_rating: Rating | None = None
    homework_rating: Rating | None = None
    participation_rating: Rating | None = None
    reading_writing_rating: Rating | None = None
    math_rating: Rating | None = None
    discipline_rating: Rating | None = None
    strengths: LongText = None
    improvements: LongText = None
    recommendation: LongText = None
    predicted_score: PredictedScore | None = None


class EvaluationCreate(EvaluationFields):
    student_id: int
    period_label: PeriodLabel
    visible_to_student: bool = False


class EvaluationUpdate(EvaluationFields):
    period_label: PeriodLabel | None = None
    visible_to_student: bool | None = None

    @model_validator(mode="after")
    def _required_not_null(self) -> "EvaluationUpdate":
        for field in ("period_label", "visible_to_student"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} can't be null")
        return self


class StudentEvaluationView(BaseSchema):
    """What the student sees: no record of whether it went to their parents."""

    id: int
    class_id: int
    student_id: int
    student_name: str | None = None
    teacher_id: int | None = None
    teacher_name: str | None = None
    period_label: str
    attendance_rating: int | None = None
    homework_rating: int | None = None
    participation_rating: int | None = None
    reading_writing_rating: int | None = None
    math_rating: int | None = None
    discipline_rating: int | None = None
    strengths: str | None = None
    improvements: str | None = None
    recommendation: str | None = None
    predicted_score: int | None = None
    visible_to_student: bool
    created_at: UTCDateTime
    updated_at: UTCDateTime


class EvaluationResponse(StudentEvaluationView):
    shared_with_parents_at: UTCDateTime | None = None
    shared_with_parents_by_id: int | None = None


# ===== Overview =====


class AtRiskStudent(BaseSchema):
    student_id: int
    full_name: str | None = None
    reasons: list[str]


class ClassOverview(BaseSchema):
    student_count: int
    lessons_completed: int
    lessons_upcoming: int
    attendance_rate: float | None = None
    average_overall: float | None = None
    homework_completion_rate: float | None = None
    at_risk: list[AtRiskStudent]
    upcoming_lessons: list[LessonResponse]


# ===== The student's own view (/my/classes) =====


class LessonLite(BaseSchema):
    id: int
    title: str
    topic: str | None = None
    starts_at: UTCDateTime
    duration_minutes: int
    status: LessonStatus
    materials_url: str | None = None


class MyLesson(LessonLite):
    my_attendance: AttendanceStatus | None = None


class MySubmission(BaseSchema):
    status: SubmissionStatus
    grade: float | None = None
    feedback: str | None = None
    submitted_at: UTCDateTime | None = None
    is_late: bool = False
    content: str | None = None
    attachment_url: str | None = None


class MyAssignment(BaseSchema):
    id: int
    title: str
    description: str | None = None
    category: AssignmentCategory
    assignment_type: AssignmentType
    max_score: float
    due_date: UTCDateTime | None = None
    allow_late_submission: bool
    test_id: int | None = None
    course_id: int | None = None
    course_topic_id: int | None = None
    my_submission: MySubmission


class MySummary(BaseSchema):
    category_averages: dict[str, float]
    overall: float | None = None
    attendance_rate: float | None = None
    missing_count: int = 0


class MyClassListItem(BaseSchema):
    id: int
    name: str
    teacher_name: str | None = None
    schedule: str | None = None
    next_lesson: LessonLite | None = None
    pending_assignments: int = 0
    overall: float | None = None
    attendance_rate: float | None = None


class MyClassDetail(BaseSchema):
    id: int
    name: str
    description: str | None = None
    schedule: str | None = None
    teacher_name: str | None = None
    lessons: list[MyLesson]
    assignments: list[MyAssignment]
    evaluations: list[StudentEvaluationView]
    summary: MySummary


class SubmitPayload(BaseModel):
    content: Annotated[
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=10000)] | None,
        AfterValidator(_blank_to_none),
    ] = None
    attachment_url: Url = None

    @model_validator(mode="after")
    def _something_to_submit(self) -> "SubmitPayload":
        if not self.content and not self.attachment_url:
            raise ValueError("Write an answer or add a link")
        return self


# ===== Marketing (student detail) =====


class MarketingClass(BaseSchema):
    class_id: int
    class_name: str
    teacher_name: str | None = None
    attendance_rate: float | None = None
    overall: float | None = None


class MarketingEvaluation(EvaluationResponse):
    class_name: str
