import random
from collections.abc import Collection
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import get_db
from app.core.deps import ActiveUser, AdminUser, is_admin
from app.models.courses import (
    Course,
    CourseEnrollment,
    CourseTopic,
    HomeworkAnswer,
    HomeworkAttempt,
    HomeworkPool,
    TopicLesson,
)
from app.models.test import Question, Test, TestModule
from app.schemas.courses import (
    CourseCreate,
    CourseDetail,
    CourseSummary,
    CourseUpdate,
    EnrollRequest,
    HomeworkAnswerReview,
    HomeworkAnswerSubmit,
    HomeworkReviewResponse,
    HomeworkStartResponse,
    HomeworkSubmitRequest,
    HomeworkSubmitResponse,
    LessonCreate,
    LessonResponse,
    LessonUpdate,
    PoolAddRequest,
    TopicCreate,
    TopicDetail,
    TopicSummary,
    TopicUpdate,
)

router = APIRouter(prefix="/courses", tags=["courses"])


def _homework_questions(ids: Collection[int]) -> Select[tuple[Question]]:
    """The questions of `ids` a homework may show. Never one from a mock: a test can
    become a mock after its questions were pooled, and homework review shows answers."""
    return (
        select(Question)
        .join(TestModule, Question.module_id == TestModule.id)
        .join(Test, TestModule.test_id == Test.id)
        .where(Question.id.in_(list(ids)), Test.is_mock.is_(False))
    )


def _require_enrollment(user_id: int, course_id: int):
    """Returns a SQLAlchemy condition checking enrollment."""
    return (CourseEnrollment.user_id == user_id) & (CourseEnrollment.course_id == course_id)


async def _check_enrolled(db: AsyncSession, user_id: int, course_id: int, admin: bool) -> None:
    if admin:
        return
    result = await db.execute(
        select(CourseEnrollment).where(
            CourseEnrollment.user_id == user_id,
            CourseEnrollment.course_id == course_id,
        )
    )
    if not result.scalar_one_or_none():
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not enrolled in this course")


def _own_attempt(attempt_id: int, user_id: int, course_id: int, topic_id: int):
    """Select the user's homework attempt, only if it belongs to this topic of this course."""
    return (
        select(HomeworkAttempt)
        .join(CourseTopic, CourseTopic.id == HomeworkAttempt.topic_id)
        .where(
            HomeworkAttempt.id == attempt_id,
            HomeworkAttempt.user_id == user_id,
            HomeworkAttempt.topic_id == topic_id,
            CourseTopic.course_id == course_id,
        )
    )


# ──────────────────────────────────────────────
# Student endpoints
# ──────────────────────────────────────────────

@router.get("", response_model=list[CourseSummary])
async def list_my_courses(
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Return courses the current user is enrolled in (or all published courses for admins)."""
    if is_admin(current_user):
        result = await db.execute(
            select(Course)
            .options(selectinload(Course.topics))
            .order_by(Course.order_index)
        )
        courses = result.scalars().all()
    else:
        result = await db.execute(
            select(Course)
            .join(CourseEnrollment, (CourseEnrollment.course_id == Course.id) & (CourseEnrollment.user_id == current_user.id))
            .where(Course.is_published == True)
            .options(selectinload(Course.topics))
            .order_by(Course.order_index)
        )
        courses = result.scalars().all()

    out = []
    for c in courses:
        cs = CourseSummary.model_validate(c)
        cs.topic_count = len(c.topics)
        out.append(cs)
    return out


@router.get("/{course_id}", response_model=CourseDetail)
async def get_course(
    course_id: int,
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    result = await db.execute(
        select(Course)
        .where(Course.id == course_id)
        .options(
            selectinload(Course.topics)
            .selectinload(CourseTopic.lessons),
            selectinload(Course.topics)
            .selectinload(CourseTopic.homework_pool),
        )
    )
    course = result.scalar_one_or_none()
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")

    await _check_enrolled(db, current_user.id, course_id, is_admin(current_user))

    cd = CourseDetail.model_validate(course)
    cd.topic_count = len(course.topics)
    cd.topics = []
    for t in course.topics:
        ts = TopicSummary.model_validate(t)
        ts.lesson_count = len(t.lessons)
        ts.pool_count = len(t.homework_pool)
        cd.topics.append(ts)
    return cd


@router.get("/{course_id}/topics/{topic_id}", response_model=TopicDetail)
async def get_topic(
    course_id: int,
    topic_id: int,
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    await _check_enrolled(db, current_user.id, course_id, is_admin(current_user))

    result = await db.execute(
        select(CourseTopic)
        .where(CourseTopic.id == topic_id, CourseTopic.course_id == course_id)
        .options(
            selectinload(CourseTopic.lessons),
            selectinload(CourseTopic.homework_pool),
        )
    )
    topic = result.scalar_one_or_none()
    if not topic:
        raise HTTPException(status_code=404, detail="Topic not found")

    td = TopicDetail.model_validate(topic)
    td.lesson_count = len(topic.lessons)
    td.pool_count = len(topic.homework_pool)
    td.lessons = [LessonResponse.model_validate(l) for l in topic.lessons if l.is_published]
    return td


# ── Homework ──

@router.get("/{course_id}/topics/{topic_id}/homework/{attempt_id}/questions")
async def get_homework_questions(
    course_id: int,
    topic_id: int,
    attempt_id: int,
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Return question data for a homework attempt (for display during the attempt)."""
    result = await db.execute(_own_attempt(attempt_id, current_user.id, course_id, topic_id))
    attempt = result.scalar_one_or_none()
    if not attempt:
        raise HTTPException(status_code=404, detail="Attempt not found")

    q_result = await db.execute(
        _homework_questions(attempt.question_ids_used).options(selectinload(Question.passage))
    )
    questions = {q.id: q for q in q_result.scalars().all()}

    out = []
    for qid in attempt.question_ids_used:
        q = questions.get(qid)
        if not q:
            continue
        out.append({
            "id": q.id,
            "question_text": q.question_text,
            "question_type": q.question_type.value,
            "options": q.options,
            "question_image_url": q.question_image_url,
            "passage": (
                {"text": q.passage.content, "title": q.passage.title} if q.passage else None
            ),
        })
    return out


@router.post("/{course_id}/topics/{topic_id}/homework/start", response_model=HomeworkStartResponse)
async def start_homework(
    course_id: int,
    topic_id: int,
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    await _check_enrolled(db, current_user.id, course_id, is_admin(current_user))
    topic_in_course = await db.scalar(
        select(CourseTopic.id).where(CourseTopic.id == topic_id, CourseTopic.course_id == course_id)
    )
    if topic_in_course is None:
        raise HTTPException(status_code=404, detail="Topic not found")

    result = await db.execute(
        select(HomeworkPool)
        .join(Question, HomeworkPool.question_id == Question.id)
        .join(TestModule, Question.module_id == TestModule.id)
        .join(Test, TestModule.test_id == Test.id)
        .where(HomeworkPool.topic_id == topic_id, Test.is_mock.is_(False))
        .order_by(HomeworkPool.order_index)
    )
    pool_items = result.scalars().all()
    if not pool_items:
        raise HTTPException(status_code=400, detail="No questions in homework pool for this topic")

    all_ids = [p.question_id for p in pool_items]
    count = min(20, len(all_ids))
    selected_ids = random.sample(all_ids, count)

    attempt = HomeworkAttempt(
        user_id=current_user.id,
        topic_id=topic_id,
        question_ids_used=selected_ids,
    )
    db.add(attempt)
    await db.flush()

    return HomeworkStartResponse(
        attempt_id=attempt.id,
        topic_id=topic_id,
        question_ids=selected_ids,
        total=len(selected_ids),
    )


@router.post("/{course_id}/topics/{topic_id}/homework/{attempt_id}/submit", response_model=HomeworkSubmitResponse)
async def submit_homework(
    course_id: int,
    topic_id: int,
    attempt_id: int,
    data: HomeworkSubmitRequest,
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    result = await db.execute(
        _own_attempt(attempt_id, current_user.id, course_id, topic_id).where(
            HomeworkAttempt.completed_at.is_(None)
        )
    )
    attempt = result.scalar_one_or_none()
    if not attempt:
        raise HTTPException(status_code=404, detail="Attempt not found or already submitted")

    # Only the questions this attempt was given, once each; the review shows correct
    # answers, so anything else would reveal answers to arbitrary questions
    assigned = set(attempt.question_ids_used or [])
    answers: dict[int, HomeworkAnswerSubmit] = {}
    for ans in data.answers:
        if ans.question_id in assigned:
            answers.setdefault(ans.question_id, ans)
    q_result = await db.execute(_homework_questions(assigned))
    questions = {q.id: q for q in q_result.scalars().all()}

    correct_count = 0
    for ans in answers.values():
        q = questions.get(ans.question_id)
        if not q:
            continue
        is_correct = bool(ans.answer and ans.answer in q.correct_answer)
        if is_correct:
            correct_count += 1
        db.add(HomeworkAnswer(
            attempt_id=attempt_id,
            question_id=ans.question_id,
            user_answer=ans.answer,
            is_correct=is_correct,
        ))

    total = len(questions)  # unanswered questions count as wrong; deleted ones don't count
    attempt.score_correct = correct_count
    attempt.score_total = total
    attempt.completed_at = datetime.now(UTC)

    pct = round(correct_count / total * 100, 1) if total > 0 else 0.0
    return HomeworkSubmitResponse(
        attempt_id=attempt_id,
        score_correct=correct_count,
        score_total=total,
        percentage=pct,
    )


@router.get("/{course_id}/topics/{topic_id}/homework/{attempt_id}/review", response_model=HomeworkReviewResponse)
async def review_homework(
    course_id: int,
    topic_id: int,
    attempt_id: int,
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    result = await db.execute(
        _own_attempt(attempt_id, current_user.id, course_id, topic_id).options(
            selectinload(HomeworkAttempt.answers)
        )
    )
    attempt = result.scalar_one_or_none()
    if not attempt:
        raise HTTPException(status_code=404, detail="Attempt not found")

    # Older attempts may hold answers to questions they weren't given; never reveal those
    assigned = set(attempt.question_ids_used or [])
    own_answers = [a for a in attempt.answers if a.question_id in assigned]
    q_ids = [a.question_id for a in own_answers]
    q_result = await db.execute(_homework_questions(q_ids))
    questions = {q.id: q for q in q_result.scalars().all()}

    answers_out = []
    for ans in own_answers:
        q = questions.get(ans.question_id)
        if not q:
            continue
        answers_out.append(HomeworkAnswerReview(
            question_id=ans.question_id,
            user_answer=ans.user_answer,
            is_correct=ans.is_correct,
            correct_answer=q.correct_answer,
            question_text=q.question_text,
            options=q.options,
            question_type=q.question_type.value,
            explanation=q.explanation,
        ))

    total = attempt.score_total or 0
    correct = attempt.score_correct or 0
    pct = round(correct / total * 100, 1) if total > 0 else 0.0

    return HomeworkReviewResponse(
        attempt_id=attempt_id,
        topic_id=topic_id,
        score_correct=correct,
        score_total=total,
        percentage=pct,
        completed_at=attempt.completed_at,
        answers=answers_out,
    )


# ──────────────────────────────────────────────
# Admin endpoints
# ──────────────────────────────────────────────

@router.post("", response_model=CourseSummary, status_code=status.HTTP_201_CREATED)
async def create_course(
    data: CourseCreate,
    _admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    course = Course(**data.model_dump())
    db.add(course)
    await db.flush()
    cs = CourseSummary.model_validate(course)
    cs.topic_count = 0
    return cs


@router.patch("/{course_id}", response_model=CourseSummary)
async def update_course(
    course_id: int,
    data: CourseUpdate,
    _admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    result = await db.execute(select(Course).where(Course.id == course_id).options(selectinload(Course.topics)))
    course = result.scalar_one_or_none()
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")
    for k, v in data.model_dump(exclude_none=True).items():
        setattr(course, k, v)
    cs = CourseSummary.model_validate(course)
    cs.topic_count = len(course.topics)
    return cs


@router.post("/{course_id}/topics", response_model=TopicSummary, status_code=status.HTTP_201_CREATED)
async def create_topic(
    course_id: int,
    data: TopicCreate,
    _admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    result = await db.execute(select(Course).where(Course.id == course_id))
    if not result.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Course not found")
    topic = CourseTopic(course_id=course_id, **data.model_dump())
    db.add(topic)
    await db.flush()
    ts = TopicSummary.model_validate(topic)
    ts.lesson_count = 0
    ts.pool_count = 0
    return ts


@router.patch("/{course_id}/topics/{topic_id}", response_model=TopicSummary)
async def update_topic(
    course_id: int,
    topic_id: int,
    data: TopicUpdate,
    _admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    result = await db.execute(
        select(CourseTopic)
        .where(CourseTopic.id == topic_id, CourseTopic.course_id == course_id)
        .options(selectinload(CourseTopic.lessons), selectinload(CourseTopic.homework_pool))
    )
    topic = result.scalar_one_or_none()
    if not topic:
        raise HTTPException(status_code=404, detail="Topic not found")
    for k, v in data.model_dump(exclude_none=True).items():
        setattr(topic, k, v)
    ts = TopicSummary.model_validate(topic)
    ts.lesson_count = len(topic.lessons)
    ts.pool_count = len(topic.homework_pool)
    return ts


@router.post("/{course_id}/topics/{topic_id}/lessons", response_model=LessonResponse, status_code=status.HTTP_201_CREATED)
async def create_lesson(
    course_id: int,
    topic_id: int,
    data: LessonCreate,
    _admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    result = await db.execute(
        select(CourseTopic).where(CourseTopic.id == topic_id, CourseTopic.course_id == course_id)
    )
    if not result.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Topic not found")
    lesson = TopicLesson(topic_id=topic_id, **data.model_dump())
    db.add(lesson)
    await db.flush()
    return LessonResponse.model_validate(lesson)


@router.patch("/{course_id}/topics/{topic_id}/lessons/{lesson_id}", response_model=LessonResponse)
async def update_lesson(
    course_id: int,
    topic_id: int,
    lesson_id: int,
    data: LessonUpdate,
    _admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    result = await db.execute(
        select(TopicLesson)
        .where(TopicLesson.id == lesson_id, TopicLesson.topic_id == topic_id)
    )
    lesson = result.scalar_one_or_none()
    if not lesson:
        raise HTTPException(status_code=404, detail="Lesson not found")
    for k, v in data.model_dump(exclude_none=True).items():
        setattr(lesson, k, v)
    return LessonResponse.model_validate(lesson)


@router.delete("/{course_id}/topics/{topic_id}/lessons/{lesson_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_lesson(
    course_id: int,
    topic_id: int,
    lesson_id: int,
    _admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    result = await db.execute(
        select(TopicLesson).where(TopicLesson.id == lesson_id, TopicLesson.topic_id == topic_id)
    )
    lesson = result.scalar_one_or_none()
    if not lesson:
        raise HTTPException(status_code=404, detail="Lesson not found")
    await db.delete(lesson)


@router.post("/{course_id}/topics/{topic_id}/pool", status_code=status.HTTP_201_CREATED)
async def add_to_pool(
    course_id: int,
    topic_id: int,
    data: PoolAddRequest,
    _admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    result = await db.execute(
        select(HomeworkPool).where(
            HomeworkPool.topic_id == topic_id,
            HomeworkPool.question_id == data.question_id,
        )
    )
    if result.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Question already in pool")

    q_check = await db.execute(
        select(Test.is_mock)
        .select_from(Question)
        .join(TestModule, Question.module_id == TestModule.id)
        .join(Test, TestModule.test_id == Test.id)
        .where(Question.id == data.question_id)
    )
    is_mock = q_check.scalar_one_or_none()
    if is_mock is None:
        raise HTTPException(status_code=404, detail="Question not found")
    # Homework review shows answers, and a mock's answers stay held (same rule as drills)
    if is_mock:
        raise HTTPException(
            status_code=422, detail="Questions from a mock test can't be used as homework"
        )

    pool_item = HomeworkPool(topic_id=topic_id, question_id=data.question_id)
    db.add(pool_item)
    return {"message": "Added to pool", "question_id": data.question_id}


@router.delete("/{course_id}/topics/{topic_id}/pool/{question_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_from_pool(
    course_id: int,
    topic_id: int,
    question_id: int,
    _admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    result = await db.execute(
        select(HomeworkPool).where(
            HomeworkPool.topic_id == topic_id,
            HomeworkPool.question_id == question_id,
        )
    )
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="Question not in pool")
    await db.delete(item)


@router.post("/{course_id}/enroll", status_code=status.HTTP_201_CREATED)
async def enroll_student(
    course_id: int,
    data: EnrollRequest,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    result = await db.execute(
        select(CourseEnrollment).where(
            CourseEnrollment.user_id == data.user_id,
            CourseEnrollment.course_id == course_id,
        )
    )
    if result.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="User already enrolled")

    enrollment = CourseEnrollment(
        user_id=data.user_id,
        course_id=course_id,
        enrolled_by_admin_id=admin.id,
    )
    db.add(enrollment)
    return {"message": "Enrolled", "user_id": data.user_id, "course_id": course_id}


@router.delete("/{course_id}/enroll/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def unenroll_student(
    course_id: int,
    user_id: int,
    _admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    result = await db.execute(
        select(CourseEnrollment).where(
            CourseEnrollment.user_id == user_id,
            CourseEnrollment.course_id == course_id,
        )
    )
    enrollment = result.scalar_one_or_none()
    if not enrollment:
        raise HTTPException(status_code=404, detail="Enrollment not found")
    await db.delete(enrollment)


@router.get("/{course_id}/enrollments")
async def list_enrollments(
    course_id: int,
    _admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    result = await db.execute(
        select(CourseEnrollment).where(CourseEnrollment.course_id == course_id)
    )
    enrollments = result.scalars().all()
    return [{"user_id": e.user_id, "enrolled_at": e.enrolled_at} for e in enrollments]
