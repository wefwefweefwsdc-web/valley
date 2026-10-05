"""
A student's own classes: lessons with their attendance, published assignments with their marks,
evaluations the teacher chose to show them, and handing in online (manual) assignments.

Only the caller's own data is ever returned, and a class they are not an active member of is a
404. Nothing here returns a phone number or says whether an evaluation went to the parents.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import get_db
from app.core.deps import ActiveUser
from app.models import CourseTopic
from app.models.classes import ClassLesson, LessonAttendance, StudentEvaluation
from app.models.organization import Assignment, AssignmentSubmission, Class, ClassStudent
from app.schemas.classes import (
    LessonLite,
    MyAssignment,
    MyClassDetail,
    MyClassListItem,
    MyLesson,
    MySubmission,
    MySummary,
    StudentEvaluationView,
    SubmitPayload,
)
from app.services import class_service
from app.services.class_service import as_utc, now_utc

router = APIRouter(prefix="/my/classes", tags=["My classes"])

DbSession = Annotated[AsyncSession, Depends(get_db)]


def _teacher_name(cls: Class) -> str | None:
    return cls.teacher.full_name if cls.teacher else None


def _lesson_lite(lesson: ClassLesson) -> LessonLite:
    return LessonLite(
        id=lesson.id,
        title=lesson.title,
        topic=lesson.topic,
        starts_at=lesson.starts_at,
        duration_minutes=lesson.duration_minutes,
        status=lesson.status,
        materials_url=lesson.materials_url,
    )


def _my_submission(sub: AssignmentSubmission | None, state: str) -> MySubmission:
    return MySubmission(
        status=state,
        grade=sub.grade if sub else None,
        feedback=sub.feedback if sub else None,
        submitted_at=sub.submitted_at if sub else None,
        is_late=bool(sub.is_late) if sub else False,
        content=sub.content if sub else None,
        attachment_url=sub.attachment_url if sub else None,
    )


@router.get("", response_model=list[MyClassListItem])
async def my_classes(user: ActiveUser, db: DbSession):
    classes = (
        await db.scalars(
            select(Class)
            .join(ClassStudent, ClassStudent.class_id == Class.id)
            .where(
                Class.is_active.is_(True),
                ClassStudent.student_id == user.id,
                ClassStudent.is_active.is_(True),
            )
            .options(selectinload(Class.teacher))
            .order_by(Class.name, Class.id)
        )
    ).all()
    if not classes:
        return []

    standings = await class_service.class_standings_many(db, classes, [user.id])
    now = now_utc()
    upcoming = await db.scalars(
        select(ClassLesson)
        .where(
            ClassLesson.class_id.in_([cls.id for cls in classes]),
            ClassLesson.status == "scheduled",
            ClassLesson.starts_at >= now,
        )
        .order_by(ClassLesson.starts_at, ClassLesson.id)
    )
    next_lesson: dict[int, ClassLesson] = {}
    for lesson in upcoming.all():
        next_lesson.setdefault(lesson.class_id, lesson)

    items = []
    for cls in classes:
        mine = standings[cls.id].students[user.id]
        lesson = next_lesson.get(cls.id)
        items.append(
            MyClassListItem(
                id=cls.id,
                name=cls.name,
                teacher_name=_teacher_name(cls),
                schedule=cls.schedule,
                next_lesson=_lesson_lite(lesson) if lesson else None,
                pending_assignments=sum(
                    1 for cell in mine.cells.values() if cell.status == "pending"
                ),
                overall=mine.overall,
                attendance_rate=mine.attendance_rate,
            )
        )
    return items


@router.get("/{class_id}", response_model=MyClassDetail)
async def my_class(class_id: int, user: ActiveUser, db: DbSession):
    cls = await class_service.get_class_for_member(db, class_id, user)
    standings = await class_service.class_standings(db, cls, [user.id])
    mine = standings.students[user.id]

    lessons = (
        await db.scalars(
            select(ClassLesson)
            .where(ClassLesson.class_id == cls.id)
            .order_by(ClassLesson.starts_at, ClassLesson.id)
        )
    ).all()
    my_marks = dict(
        (
            await db.execute(
                select(LessonAttendance.lesson_id, LessonAttendance.status).where(
                    LessonAttendance.lesson_id.in_([lesson.id for lesson in lessons]),
                    LessonAttendance.student_id == user.id,
                )
            )
        )
        .tuples()
        .all()
    )

    topic_ids = {a.course_topic_id for a in standings.assignments if a.course_topic_id}
    courses = (
        dict(
            (
                await db.execute(
                    select(CourseTopic.id, CourseTopic.course_id).where(
                        CourseTopic.id.in_(topic_ids)
                    )
                )
            )
            .tuples()
            .all()
        )
        if topic_ids
        else {}
    )

    evaluations = (
        await db.scalars(
            select(StudentEvaluation)
            .where(
                StudentEvaluation.class_id == cls.id,
                StudentEvaluation.student_id == user.id,
                StudentEvaluation.visible_to_student.is_(True),
            )
            .order_by(StudentEvaluation.created_at.desc(), StudentEvaluation.id.desc())
        )
    ).all()
    names = await class_service.display_names(
        db, [e.teacher_id for e in evaluations], email_fallback=False
    )
    names[user.id] = user.full_name or user.email

    return MyClassDetail(
        id=cls.id,
        name=cls.name,
        description=cls.description,
        schedule=cls.schedule,
        teacher_name=_teacher_name(cls),
        lessons=[
            MyLesson(**_lesson_lite(lesson).model_dump(), my_attendance=my_marks.get(lesson.id))
            for lesson in lessons
        ],
        assignments=[
            MyAssignment(
                id=a.id,
                title=a.title,
                description=a.description,
                category=a.category,
                assignment_type=a.assignment_type,
                max_score=a.max_score,
                due_date=a.due_date,
                allow_late_submission=a.allow_late_submission,
                test_id=a.test_id,
                course_id=courses.get(a.course_topic_id),
                course_topic_id=a.course_topic_id,
                my_submission=_my_submission(
                    standings.submissions.get((a.id, user.id)), mine.cells[a.id].status
                ),
            )
            for a in standings.assignments
        ],
        evaluations=[
            StudentEvaluationView(**class_service.evaluation_fields(evaluation, names))
            for evaluation in evaluations
        ],
        summary=MySummary(
            category_averages=mine.category_averages,
            overall=mine.overall,
            attendance_rate=mine.attendance_rate,
            missing_count=mine.missing_count,
        ),
    )


@router.post("/{class_id}/assignments/{assignment_id}/submit", response_model=MySubmission)
async def submit_assignment(
    class_id: int,
    assignment_id: int,
    payload: SubmitPayload,
    user: ActiveUser,
    db: DbSession,
):
    """
    Hand in (or replace) an answer to a manual assignment. Not once it is graded, and not after
    the deadline unless the teacher allows late work, which is then marked late.
    """
    cls = await class_service.get_class_for_member(db, class_id, user)
    assignment = await db.scalar(
        select(Assignment).where(
            Assignment.id == assignment_id,
            Assignment.class_id == cls.id,
            Assignment.is_published.is_(True),
        )
    )
    if assignment is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignment not found")
    if assignment.assignment_type != "manual":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This assignment isn't handed in here",
        )

    sub = await db.scalar(
        select(AssignmentSubmission).where(
            AssignmentSubmission.assignment_id == assignment.id,
            AssignmentSubmission.student_id == user.id,
        )
    )
    if sub is not None and sub.grade is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="This assignment is already graded"
        )

    now = now_utc()
    due = as_utc(assignment.due_date)
    is_late = due is not None and now > due
    if is_late and not assignment.allow_late_submission:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The deadline for this assignment has passed",
        )

    if sub is None:
        sub = AssignmentSubmission(assignment_id=assignment.id, student_id=user.id)
        db.add(sub)
    sub.content = payload.content
    sub.attachment_url = payload.attachment_url
    sub.submitted_at = now
    sub.is_late = is_late
    sub.status = "submitted"
    try:
        await db.flush()
    except IntegrityError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Already submitted; reload and try again"
        ) from None
    return _my_submission(sub, "submitted")
