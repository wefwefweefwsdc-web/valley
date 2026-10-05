from datetime import datetime

from pydantic import BaseModel, ConfigDict


# ── Question schemas ───────────────────────────────────────────────────────────

class PollOptionSchema(BaseModel):
    id: str
    text: str


class PollQuestionCreate(BaseModel):
    question_text: str
    options: list[PollOptionSchema] | None = None  # None = open text answer
    order_index: int = 0
    correct_answer: str | None = None
    explanation: str | None = None


class PollQuestionUpdate(BaseModel):
    question_text: str | None = None
    options: list[PollOptionSchema] | None = None
    order_index: int | None = None
    correct_answer: str | None = None
    explanation: str | None = None


class PollQuestionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    poll_id: int
    order_index: int
    question_text: str
    options: list[PollOptionSchema] | None = None
    correct_answer: str | None = None
    explanation: str | None = None


# ── Poll schemas ───────────────────────────────────────────────────────────────

class PollCreate(BaseModel):
    title: str
    description: str | None = None
    time_limit_minutes: int | None = None
    questions: list[PollQuestionCreate] = []


class PollUpdate(BaseModel):
    title: str | None = None
    description: str | None = None
    is_active: bool | None = None
    time_limit_minutes: int | None = None


class PollResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    description: str | None = None
    access_code: str
    is_active: bool
    time_limit_minutes: int | None = None
    created_at: datetime
    question_count: int = 0
    attempt_count: int = 0


class PollDetailResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    description: str | None = None
    access_code: str
    is_active: bool
    time_limit_minutes: int | None = None
    created_at: datetime
    questions: list[PollQuestionResponse] = []


class PollListResponse(BaseModel):
    items: list[PollResponse]
    total: int


# ── Attempt schemas ────────────────────────────────────────────────────────────

class PollAnswerSubmit(BaseModel):
    question_id: int
    answer: str


class PollSubmitRequest(BaseModel):
    answers: list[PollAnswerSubmit]


class PollAttemptResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    poll_id: int
    user_id: int
    is_completed: bool
    created_at: datetime


# ── Results schemas (admin) ────────────────────────────────────────────────────

class StudentAnswerView(BaseModel):
    question_id: int
    question_text: str
    answer: str


class StudentResultView(BaseModel):
    user_id: int
    user_name: str
    user_email: str
    attempt_id: int
    completed_at: datetime
    answers: list[StudentAnswerView]


class QuestionResultView(BaseModel):
    question_id: int
    question_text: str
    options: list[PollOptionSchema] | None = None
    # For MC: {"A": 5, "B": 2, ...}  For text: list of answers
    answer_counts: dict[str, int] | None = None
    text_answers: list[str] | None = None
    total_responses: int


class PollResultsResponse(BaseModel):
    poll_id: int
    poll_title: str
    total_attempts: int
    completed_attempts: int
    per_question: list[QuestionResultView]
    student_results: list[StudentResultView]
