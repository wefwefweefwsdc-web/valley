from datetime import datetime

from pydantic import BaseModel


# ----- Lesson -----

class LessonCreate(BaseModel):
    title: str
    video_url: str | None = None
    description: str | None = None
    duration_minutes: int | None = None
    order_index: int = 0
    is_published: bool = True


class LessonUpdate(BaseModel):
    title: str | None = None
    video_url: str | None = None
    description: str | None = None
    duration_minutes: int | None = None
    order_index: int | None = None
    is_published: bool | None = None


class LessonResponse(BaseModel):
    id: int
    topic_id: int
    title: str
    video_url: str | None
    description: str | None
    duration_minutes: int | None
    order_index: int
    is_published: bool

    model_config = {"from_attributes": True}


# ----- Topic -----

class TopicCreate(BaseModel):
    title: str
    description: str | None = None
    order_index: int = 0


class TopicUpdate(BaseModel):
    title: str | None = None
    description: str | None = None
    order_index: int | None = None


class TopicSummary(BaseModel):
    id: int
    course_id: int
    title: str
    description: str | None
    order_index: int
    lesson_count: int = 0
    pool_count: int = 0

    model_config = {"from_attributes": True}


class TopicDetail(TopicSummary):
    lessons: list[LessonResponse] = []


# ----- Course -----

class CourseCreate(BaseModel):
    title: str
    description: str | None = None
    cover_color: str = "#4F46E5"
    order_index: int = 0
    is_published: bool = True


class CourseUpdate(BaseModel):
    title: str | None = None
    description: str | None = None
    cover_color: str | None = None
    order_index: int | None = None
    is_published: bool | None = None


class CourseSummary(BaseModel):
    id: int
    title: str
    description: str | None
    cover_color: str
    order_index: int
    is_published: bool
    topic_count: int = 0

    model_config = {"from_attributes": True}


class CourseDetail(CourseSummary):
    topics: list[TopicSummary] = []


# ----- Homework -----

class HomeworkStartResponse(BaseModel):
    attempt_id: int
    topic_id: int
    question_ids: list[int]
    total: int


class HomeworkAnswerSubmit(BaseModel):
    question_id: int
    answer: str | None = None


class HomeworkSubmitRequest(BaseModel):
    answers: list[HomeworkAnswerSubmit]


class HomeworkSubmitResponse(BaseModel):
    attempt_id: int
    score_correct: int
    score_total: int
    percentage: float


class HomeworkAnswerReview(BaseModel):
    question_id: int
    user_answer: str | None
    is_correct: bool
    correct_answer: list[str]
    question_text: str
    options: list[dict] | None
    question_type: str
    explanation: str | None

    model_config = {"from_attributes": True}


class HomeworkReviewResponse(BaseModel):
    attempt_id: int
    topic_id: int
    score_correct: int
    score_total: int
    percentage: float
    completed_at: datetime | None
    answers: list[HomeworkAnswerReview]


class HomeworkAttemptSummary(BaseModel):
    id: int
    topic_id: int
    started_at: datetime
    completed_at: datetime | None
    score_correct: int | None
    score_total: int | None

    model_config = {"from_attributes": True}


# ----- Admin -----

class PoolAddRequest(BaseModel):
    question_id: int


class EnrollRequest(BaseModel):
    user_id: int
