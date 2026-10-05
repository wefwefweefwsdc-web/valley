"""
Teachers' and admins' class management: roster, lessons and attendance, assignments and marks,
the gradebook, evaluations and an overview.

A teacher sees only the classes they teach; any other class id is a 404, including every nested
route. Admins see all classes. Nothing here returns a phone number.
"""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import get_db
from app.core.deps import AdminUser, TeacherOrAdmin, is_admin
from app.models import Course, CourseTopic, HomeworkPool, Test, TestType, User, UserRole
from app.models.classes import (
    AUTO_GRADED_TYPES,
    ClassLesson,
    LessonAttendance,
    StudentEvaluation,
)
from app.models.organization import (
    Assignment,
    AssignmentSubmission,
    Class,
    ClassStudent,
    StudentAssignment,
)
from app.schemas.classes import (
    AssignmentCreate,
    AssignmentResponse,
    AssignmentStats,
    AssignmentUpdate,
    AtRiskStudent,
    AttendanceCounts,
    AttendanceRow,
    AttendanceUpdate,
    ClassCreate,
    ClassDetail,
    ClassOverview,
    ClassStudentItem,
    ClassSummary,
    ClassUpdate,
    CourseOption,
    EvaluationCreate,
    EvaluationResponse,
    EvaluationUpdate,
    GradebookAssignment,
    GradebookCell,
    GradebookResponse,
    GradebookStudent,
    GradesUpdate,
    LessonCreate,
    LessonResponse,
    LessonUpdate,
    StudentIdsPayload,
    SubmissionRow,
    SyncResult,
    TeacherRef,
    TopicOption,
    UserBrief,
)
from app.services import class_service
from app.services.class_service import as_utc, now_utc

router = APIRouter(prefix="/classes", tags=["Classes"])

DbSession = Annotated[AsyncSession, Depends(get_db)]

TEACHING_ROLES = (UserRole.TEACHER, UserRole.ADMIN, UserRole.SUPER_ADMIN)


def _not_found(what: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"{what} not found")


def _unprocessable(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=detail)


# ===== Classes =====


async def _class_counts(
    db: AsyncSession, class_ids: list[int]
) -> tuple[dict[int, int], dict[int, datetime]]:
    """Active students and the next scheduled lesson, per class."""
    if not class_ids:
        return {}, {}
    students = await db.execute(
        select(ClassStudent.class_id, func.count())
        .where(ClassStudent.class_id.in_(class_ids), ClassStudent.is_active.is_(True))
        .group_by(ClassStudent.class_id)
    )
    next_lessons = await db.execute(
        select(ClassLesson.class_id, func.min(ClassLesson.starts_at))
        .where(
            ClassLesson.class_id.in_(class_ids),
            ClassLesson.status == "scheduled",
            ClassLesson.starts_at >= now_utc(),
        )
        .group_by(ClassLesson.class_id)
    )
    return dict(students.tuples().all()), dict(next_lessons.tuples().all())


def _summary_fields(cls: Class, student_count: int, next_lesson_at: datetime | None) -> dict:
    teacher = cls.teacher
    return {
        "id": cls.id,
        "name": cls.name,
        "description": cls.description,
        "schedule": cls.schedule,
        "start_date": cls.start_date,
        "end_date": cls.end_date,
        "is_active": cls.is_active,
        "teacher": TeacherRef(id=teacher.id, full_name=teacher.full_name) if teacher else None,
        "student_count": student_count,
        "next_lesson_at": as_utc(next_lesson_at),
        "created_at": cls.created_at,
    }


async def _class_detail(db: AsyncSession, cls: Class) -> ClassDetail:
    members = await class_service.active_students(db, cls.id)
    _, next_lessons = await _class_counts(db, [cls.id])
    return ClassDetail(
        **_summary_fields(cls, len(members), next_lessons.get(cls.id)),
        grading_weights=class_service.effective_weights(cls),
        students=[
            ClassStudentItem(
                id=user.id,
                full_name=user.full_name,
                email=user.email,
                enrolled_at=membership.enrolled_at,
            )
            for user, membership in members
        ],
    )


async def _check_teacher(db: AsyncSession, teacher_id: int) -> int:
    teacher = await db.get(User, teacher_id)
    if teacher is None or not teacher.is_active or teacher.role not in TEACHING_ROLES:
        raise _unprocessable("Pick an active teacher")
    return teacher.id


async def _reload_teacher(db: AsyncSession, cls: Class) -> None:
    await db.flush()
    await db.refresh(cls, attribute_names=["teacher"])


@router.get("", response_model=list[ClassSummary])
async def list_classes(user: TeacherOrAdmin, db: DbSession, include_inactive: bool = False):
    query = select(Class).options(selectinload(Class.teacher)).order_by(Class.name, Class.id)
    if not is_admin(user):
        query = query.where(Class.teacher_id == user.id)
    if not include_inactive:
        query = query.where(Class.is_active.is_(True))
    classes = (await db.scalars(query)).all()

    counts, next_lessons = await _class_counts(db, [cls.id for cls in classes])
    return [
        ClassSummary(**_summary_fields(cls, counts.get(cls.id, 0), next_lessons.get(cls.id)))
        for cls in classes
    ]


@router.get("/teachers", response_model=list[UserBrief])
async def list_teachers(_: AdminUser, db: DbSession):
    """Who a class can be given to: active teachers (and admins, who may teach too)."""
    teachers = await db.scalars(
        select(User)
        .where(User.role.in_(TEACHING_ROLES), User.is_active.is_(True))
        .order_by(func.lower(func.coalesce(User.full_name, User.email)), User.id)
    )
    return [UserBrief(id=t.id, full_name=t.full_name, email=t.email) for t in teachers.all()]


@router.get("/course-options", response_model=list[CourseOption])
async def list_course_options(_: TeacherOrAdmin, db: DbSession):
    """Published courses whose homework can be set, whether or not the teacher is enrolled."""
    courses = await db.execute(
        select(Course.id, Course.title)
        .where(Course.is_published.is_(True))
        .order_by(Course.order_index, Course.id)
    )
    return [CourseOption(id=course_id, title=title) for course_id, title in courses.all()]


@router.get("/course-options/{course_id}/topics", response_model=list[TopicOption])
async def list_course_topic_options(course_id: int, _: TeacherOrAdmin, db: DbSession):
    course = await db.get(Course, course_id)
    if course is None or not course.is_published:
        raise _not_found("Course")
    pool = (
        select(HomeworkPool.topic_id, func.count(HomeworkPool.id).label("questions"))
        .group_by(HomeworkPool.topic_id)
        .subquery()
    )
    topics = await db.execute(
        select(CourseTopic.id, CourseTopic.title, func.coalesce(pool.c.questions, 0))
        .outerjoin(pool, pool.c.topic_id == CourseTopic.id)
        .where(CourseTopic.course_id == course.id)
        .order_by(CourseTopic.order_index, CourseTopic.id)
    )
    return [
        TopicOption(id=topic_id, title=title, pool_count=questions)
        for topic_id, title, questions in topics.all()
    ]


@router.post("", response_model=ClassDetail, status_code=status.HTTP_201_CREATED)
async def create_class(payload: ClassCreate, user: TeacherOrAdmin, db: DbSession):
    """A teacher always owns what they create; an admin may give it to a teacher."""
    teacher_id = user.id
    if is_admin(user) and payload.teacher_id is not None:
        teacher_id = await _check_teacher(db, payload.teacher_id)

    org = await class_service.get_or_create_default_org(db)
    cls = Class(
        organization_id=org.id,
        name=payload.name,
        description=payload.description,
        schedule=payload.schedule,
        start_date=payload.start_date,
        end_date=payload.end_date,
        teacher_id=teacher_id,
        grading_weights=payload.grading_weights,
        is_active=True,
    )
    db.add(cls)
    await _reload_teacher(db, cls)
    return await _class_detail(db, cls)


@router.get("/{class_id}", response_model=ClassDetail)
async def get_class(class_id: int, user: TeacherOrAdmin, db: DbSession):
    cls = await class_service.get_class_for_staff(db, class_id, user)
    return await _class_detail(db, cls)


@router.patch("/{class_id}", response_model=ClassDetail)
async def update_class(class_id: int, payload: ClassUpdate, user: TeacherOrAdmin, db: DbSession):
    cls = await class_service.get_class_for_staff(db, class_id, user)
    changes = payload.model_dump(exclude_unset=True)

    if "teacher_id" in changes:
        teacher_id = changes.pop("teacher_id")
        if teacher_id != cls.teacher_id:
            if not is_admin(user):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Only an admin can give a class to another teacher",
                )
            cls.teacher_id = await _check_teacher(db, teacher_id) if teacher_id else None

    start = changes.get("start_date", cls.start_date)
    end = changes.get("end_date", cls.end_date)
    if start and end and as_utc(end) < as_utc(start):
        raise _unprocessable("end_date must be on or after start_date")

    for field, value in changes.items():
        setattr(cls, field, value)
    await _reload_teacher(db, cls)
    return await _class_detail(db, cls)


@router.delete("/{class_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_class(class_id: int, user: TeacherOrAdmin, db: DbSession):
    """Deletes the class with its lessons, attendance, assignments, marks and evaluations."""
    cls = await class_service.get_class_for_staff(db, class_id, user)
    lesson_ids = select(ClassLesson.id).where(ClassLesson.class_id == cls.id)
    assignment_ids = select(Assignment.id).where(Assignment.class_id == cls.id)

    await db.execute(delete(StudentEvaluation).where(StudentEvaluation.class_id == cls.id))
    await db.execute(delete(LessonAttendance).where(LessonAttendance.lesson_id.in_(lesson_ids)))
    await db.execute(
        delete(AssignmentSubmission).where(AssignmentSubmission.assignment_id.in_(assignment_ids))
    )
    await db.execute(
        delete(StudentAssignment).where(StudentAssignment.assignment_id.in_(assignment_ids))
    )
    await db.execute(delete(Assignment).where(Assignment.class_id == cls.id))
    await db.execute(delete(ClassLesson).where(ClassLesson.class_id == cls.id))
    await db.execute(delete(ClassStudent).where(ClassStudent.class_id == cls.id))
    await db.execute(delete(Class).where(Class.id == cls.id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ===== Roster =====


@router.get("/{class_id}/student-search", response_model=list[UserBrief])
async def search_students(
    class_id: int,
    user: TeacherOrAdmin,
    db: DbSession,
    q: Annotated[str, Query(min_length=2, max_length=100)],
):
    """Active students not in the class yet whose name or email matches."""
    cls = await class_service.get_class_for_staff(db, class_id, user)
    members = select(ClassStudent.student_id).where(
        ClassStudent.class_id == cls.id, ClassStudent.is_active.is_(True)
    )
    pattern = f"%{q.strip()}%"
    students = await db.scalars(
        select(User)
        .where(
            User.role == UserRole.STUDENT,
            User.is_active.is_(True),
            User.id.not_in(members),
            or_(User.full_name.ilike(pattern), User.email.ilike(pattern)),
        )
        .order_by(func.lower(func.coalesce(User.full_name, User.email)), User.id)
        .limit(20)
    )
    return [UserBrief(id=s.id, full_name=s.full_name, email=s.email) for s in students.all()]


@router.post("/{class_id}/students", response_model=ClassDetail)
async def add_students(
    class_id: int, payload: StudentIdsPayload, user: TeacherOrAdmin, db: DbSession
):
    """Enrol students (only accounts with the student role); a removed student comes back."""
    cls = await class_service.get_class_for_staff(db, class_id, user)
    wanted = set(payload.student_ids)
    found = set(
        (
            await db.scalars(
                select(User.id).where(
                    User.id.in_(wanted),
                    User.role == UserRole.STUDENT,
                    User.is_active.is_(True),
                )
            )
        ).all()
    )
    if wanted - found:
        ids = ", ".join(map(str, sorted(wanted - found)))
        raise _unprocessable(f"Not active students: {ids}")

    existing = {
        m.student_id: m
        for m in (
            await db.scalars(
                select(ClassStudent).where(
                    ClassStudent.class_id == cls.id, ClassStudent.student_id.in_(wanted)
                )
            )
        ).all()
    }
    now = now_utc()
    for student_id in sorted(wanted):
        membership = existing.get(student_id)
        if membership is None:
            db.add(
                ClassStudent(
                    class_id=cls.id, student_id=student_id, enrolled_at=now, is_active=True
                )
            )
        elif not membership.is_active:
            membership.is_active = True
            membership.enrolled_at = now
    await db.flush()
    return await _class_detail(db, cls)


@router.delete("/{class_id}/students/{student_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_student(class_id: int, student_id: int, user: TeacherOrAdmin, db: DbSession):
    """Takes the student out of the class; their marks and attendance are kept."""
    cls = await class_service.get_class_for_staff(db, class_id, user)
    membership = await db.scalar(
        select(ClassStudent).where(
            ClassStudent.class_id == cls.id,
            ClassStudent.student_id == student_id,
            ClassStudent.is_active.is_(True),
        )
    )
    if membership is None:
        raise _not_found("Student")
    membership.is_active = False
    await db.flush()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ===== Lessons and attendance =====


def _lesson_response(lesson: ClassLesson, counts: dict[str, int] | None) -> LessonResponse:
    return LessonResponse(
        id=lesson.id,
        title=lesson.title,
        topic=lesson.topic,
        starts_at=lesson.starts_at,
        duration_minutes=lesson.duration_minutes,
        status=lesson.status,
        notes=lesson.notes,
        materials_url=lesson.materials_url,
        attendance=AttendanceCounts(**(counts or {})),
    )


async def _lesson_responses(
    db: AsyncSession, cls: Class, lessons: list[ClassLesson]
) -> list[LessonResponse]:
    student_ids = await class_service.active_student_ids(db, cls.id)
    counts = await class_service.lesson_attendance_summary(
        db, [lesson.id for lesson in lessons], student_ids
    )
    return [_lesson_response(lesson, counts.get(lesson.id)) for lesson in lessons]


async def _lesson_or_404(db: AsyncSession, cls: Class, lesson_id: int) -> ClassLesson:
    lesson = await db.scalar(
        select(ClassLesson).where(ClassLesson.id == lesson_id, ClassLesson.class_id == cls.id)
    )
    if lesson is None:
        raise _not_found("Lesson")
    return lesson


@router.get("/{class_id}/lessons", response_model=list[LessonResponse])
async def list_lessons(class_id: int, user: TeacherOrAdmin, db: DbSession):
    cls = await class_service.get_class_for_staff(db, class_id, user)
    await class_service.complete_started_lessons(db, [cls.id])
    lessons = await db.scalars(
        select(ClassLesson)
        .where(ClassLesson.class_id == cls.id)
        .order_by(ClassLesson.starts_at, ClassLesson.id)
    )
    return await _lesson_responses(db, cls, list(lessons.all()))


@router.post(
    "/{class_id}/lessons", response_model=LessonResponse, status_code=status.HTTP_201_CREATED
)
async def create_lesson(class_id: int, payload: LessonCreate, user: TeacherOrAdmin, db: DbSession):
    cls = await class_service.get_class_for_staff(db, class_id, user)
    lesson = ClassLesson(class_id=cls.id, created_by_id=user.id, **payload.model_dump())
    db.add(lesson)
    await db.flush()
    return (await _lesson_responses(db, cls, [lesson]))[0]


@router.patch("/{class_id}/lessons/{lesson_id}", response_model=LessonResponse)
async def update_lesson(
    class_id: int, lesson_id: int, payload: LessonUpdate, user: TeacherOrAdmin, db: DbSession
):
    cls = await class_service.get_class_for_staff(db, class_id, user)
    lesson = await _lesson_or_404(db, cls, lesson_id)
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(lesson, field, value)
    await db.flush()
    return (await _lesson_responses(db, cls, [lesson]))[0]


@router.delete("/{class_id}/lessons/{lesson_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_lesson(class_id: int, lesson_id: int, user: TeacherOrAdmin, db: DbSession):
    """Deletes the lesson and its attendance; assignments linked to it are kept, unlinked."""
    cls = await class_service.get_class_for_staff(db, class_id, user)
    lesson = await _lesson_or_404(db, cls, lesson_id)
    await db.execute(delete(LessonAttendance).where(LessonAttendance.lesson_id == lesson.id))
    await db.execute(
        update(Assignment).where(Assignment.lesson_id == lesson.id).values(lesson_id=None)
    )
    await db.execute(delete(ClassLesson).where(ClassLesson.id == lesson.id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _attendance_rows(
    db: AsyncSession, cls: Class, lesson: ClassLesson
) -> list[AttendanceRow]:
    members = await class_service.active_students(db, cls.id)
    marks = {
        mark.student_id: mark
        for mark in (
            await db.scalars(
                select(LessonAttendance).where(LessonAttendance.lesson_id == lesson.id)
            )
        ).all()
    }
    rows = []
    for student, _ in members:
        mark = marks.get(student.id)
        rows.append(
            AttendanceRow(
                student_id=student.id,
                full_name=student.full_name,
                status=mark.status if mark else None,
                note=mark.note if mark else None,
            )
        )
    return rows


@router.get("/{class_id}/lessons/{lesson_id}/attendance", response_model=list[AttendanceRow])
async def get_attendance(class_id: int, lesson_id: int, user: TeacherOrAdmin, db: DbSession):
    cls = await class_service.get_class_for_staff(db, class_id, user)
    lesson = await _lesson_or_404(db, cls, lesson_id)
    return await _attendance_rows(db, cls, lesson)


@router.put("/{class_id}/lessons/{lesson_id}/attendance", response_model=list[AttendanceRow])
async def mark_attendance(
    class_id: int,
    lesson_id: int,
    payload: AttendanceUpdate,
    user: TeacherOrAdmin,
    db: DbSession,
):
    """
    Upsert one mark per student (safe to repeat). A null status clears the mark. Marking a
    scheduled lesson that has already started completes it.
    """
    cls = await class_service.get_class_for_staff(db, class_id, user)
    lesson = await _lesson_or_404(db, cls, lesson_id)
    await class_service.require_active_members(
        db, cls.id, [record.student_id for record in payload.records]
    )

    existing = {
        mark.student_id: mark
        for mark in (
            await db.scalars(
                select(LessonAttendance).where(LessonAttendance.lesson_id == lesson.id)
            )
        ).all()
    }
    marked = False
    for record in payload.records:
        mark = existing.get(record.student_id)
        if record.status is None:
            if mark is not None:
                await db.delete(mark)
            continue
        marked = True
        if mark is None:
            mark = LessonAttendance(lesson_id=lesson.id, student_id=record.student_id)
            db.add(mark)
        mark.status = record.status
        if mark.id is None or "note" in record.model_fields_set:
            mark.note = record.note
        mark.marked_by_id = user.id

    if marked and lesson.status == "scheduled" and as_utc(lesson.starts_at) <= now_utc():
        lesson.status = "completed"
    try:
        await db.flush()
    except IntegrityError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Attendance was changed at the same time; reload and try again",
        ) from None
    return await _attendance_rows(db, cls, lesson)


# ===== Assignments and marks =====


async def _assignment_or_404(db: AsyncSession, cls: Class, assignment_id: int) -> Assignment:
    assignment = await db.scalar(
        select(Assignment).where(Assignment.id == assignment_id, Assignment.class_id == cls.id)
    )
    if assignment is None:
        raise _not_found("Assignment")
    return assignment


async def _validate_links(
    db: AsyncSession,
    cls: Class,
    assignment_type: str,
    test_id: int | None,
    course_topic_id: int | None,
    lesson_id: int | None,
) -> None:
    if assignment_type == "test":
        test = await db.get(Test, test_id) if test_id is not None else None
        if test is None:
            raise _unprocessable("Pick an existing test")
        # Marks come from the total score out of 1600, which only a full test has
        if test.test_type != TestType.FULL_TEST:
            raise _unprocessable("Only full practice tests can be assigned")
    if assignment_type == "course_homework" and (
        course_topic_id is None or await db.get(CourseTopic, course_topic_id) is None
    ):
        raise _unprocessable("Pick an existing course topic")
    if lesson_id is not None:
        in_class = await db.scalar(
            select(ClassLesson.id).where(
                ClassLesson.id == lesson_id, ClassLesson.class_id == cls.id
            )
        )
        if in_class is None:
            raise _unprocessable("The lesson belongs to another class")


async def _assignment_responses(
    db: AsyncSession, assignments: list[Assignment], student_ids: list[int]
) -> list[AssignmentResponse]:
    test_ids = {a.test_id for a in assignments if a.test_id}
    topic_ids = {a.course_topic_id for a in assignments if a.course_topic_id}
    test_titles = (
        dict((await db.execute(select(Test.id, Test.title).where(Test.id.in_(test_ids)))).all())
        if test_ids
        else {}
    )
    topic_titles = (
        dict(
            (
                await db.execute(
                    select(CourseTopic.id, CourseTopic.title).where(CourseTopic.id.in_(topic_ids))
                )
            ).all()
        )
        if topic_ids
        else {}
    )
    subs = await class_service.submissions_for(db, [a.id for a in assignments], student_ids)
    now = now_utc()

    responses = []
    for assignment in assignments:
        stats = AssignmentStats()
        percents = []
        for student_id in student_ids:
            sub = subs.get((assignment.id, student_id))
            state = class_service.submission_status(assignment, sub, now)
            setattr(stats, state, getattr(stats, state) + 1)
            if state == "graded" and assignment.max_score:
                percents.append(sub.grade / assignment.max_score * 100)
        stats.average_pct = round(sum(percents) / len(percents), 1) if percents else None
        responses.append(
            AssignmentResponse(
                id=assignment.id,
                title=assignment.title,
                description=assignment.description,
                category=assignment.category,
                assignment_type=assignment.assignment_type,
                max_score=assignment.max_score,
                due_date=assignment.due_date,
                allow_late_submission=assignment.allow_late_submission,
                is_published=assignment.is_published,
                test_id=assignment.test_id,
                test_title=test_titles.get(assignment.test_id),
                course_topic_id=assignment.course_topic_id,
                course_topic_title=topic_titles.get(assignment.course_topic_id),
                lesson_id=assignment.lesson_id,
                created_at=assignment.created_at,
                stats=stats,
            )
        )
    return responses


async def _one_assignment(db: AsyncSession, cls: Class, assignment: Assignment):
    student_ids = await class_service.active_student_ids(db, cls.id)
    await class_service.sync_auto_submissions(db, assignment, student_ids)
    return (await _assignment_responses(db, [assignment], student_ids))[0]


@router.get("/{class_id}/assignments", response_model=list[AssignmentResponse])
async def list_assignments(class_id: int, user: TeacherOrAdmin, db: DbSession):
    """All assignments, drafts included: undated last, otherwise by due date."""
    cls = await class_service.get_class_for_staff(db, class_id, user)
    student_ids = await class_service.active_student_ids(db, cls.id)
    await class_service.sync_auto_submissions(db, cls, student_ids)
    assignments = (await db.scalars(select(Assignment).where(Assignment.class_id == cls.id))).all()
    ordered = sorted(
        assignments,
        key=lambda a: (a.due_date is None, as_utc(a.due_date) or now_utc(), a.id),
    )
    return await _assignment_responses(db, ordered, student_ids)


@router.post(
    "/{class_id}/assignments",
    response_model=AssignmentResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_assignment(
    class_id: int, payload: AssignmentCreate, user: TeacherOrAdmin, db: DbSession
):
    cls = await class_service.get_class_for_staff(db, class_id, user)
    kind = payload.assignment_type
    test_id = payload.test_id if kind == "test" else None
    topic_id = payload.course_topic_id if kind == "course_homework" else None
    await _validate_links(db, cls, kind, test_id, topic_id, payload.lesson_id)

    max_score = payload.max_score
    if max_score is None:
        max_score = float(class_service.SAT_MAX_SCORE) if kind == "test" else 100.0

    assignment = Assignment(
        organization_id=cls.organization_id,
        class_id=cls.id,
        created_by_id=user.id,
        title=payload.title,
        description=payload.description,
        category=payload.category,
        assignment_type=kind,
        max_score=max_score,
        due_date=payload.due_date,
        allow_late_submission=payload.allow_late_submission,
        is_published=payload.is_published,
        test_id=test_id,
        course_topic_id=topic_id,
        lesson_id=payload.lesson_id,
    )
    db.add(assignment)
    await db.flush()
    return await _one_assignment(db, cls, assignment)


@router.patch("/{class_id}/assignments/{assignment_id}", response_model=AssignmentResponse)
async def update_assignment(
    class_id: int,
    assignment_id: int,
    payload: AssignmentUpdate,
    user: TeacherOrAdmin,
    db: DbSession,
):
    cls = await class_service.get_class_for_staff(db, class_id, user)
    assignment = await _assignment_or_404(db, cls, assignment_id)
    changes = payload.model_dump(exclude_unset=True)

    kind = changes.get("assignment_type", assignment.assignment_type)
    test_id = changes.get("test_id", assignment.test_id) if kind == "test" else None
    topic_id = (
        changes.get("course_topic_id", assignment.course_topic_id)
        if kind == "course_homework"
        else None
    )
    lesson_id = changes.get("lesson_id", assignment.lesson_id)
    await _validate_links(db, cls, kind, test_id, topic_id, lesson_id)

    for field, value in changes.items():
        setattr(assignment, field, value)
    assignment.test_id = test_id
    assignment.course_topic_id = topic_id

    if "due_date" in changes:
        # Late is measured against the deadline as it now stands
        due = as_utc(assignment.due_date)
        handed_in = await db.scalars(
            select(AssignmentSubmission).where(
                AssignmentSubmission.assignment_id == assignment.id,
                AssignmentSubmission.submitted_at.is_not(None),
            )
        )
        for sub in handed_in.all():
            sub.is_late = due is not None and as_utc(sub.submitted_at) > due
    await db.flush()
    return await _one_assignment(db, cls, assignment)


@router.delete("/{class_id}/assignments/{assignment_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_assignment(class_id: int, assignment_id: int, user: TeacherOrAdmin, db: DbSession):
    cls = await class_service.get_class_for_staff(db, class_id, user)
    assignment = await _assignment_or_404(db, cls, assignment_id)
    await db.execute(
        delete(AssignmentSubmission).where(AssignmentSubmission.assignment_id == assignment.id)
    )
    await db.execute(
        delete(StudentAssignment).where(StudentAssignment.assignment_id == assignment.id)
    )
    await db.execute(delete(Assignment).where(Assignment.id == assignment.id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _submission_rows(
    db: AsyncSession, cls: Class, assignment: Assignment
) -> list[SubmissionRow]:
    members = await class_service.active_students(db, cls.id)
    subs = await class_service.submissions_for(db, [assignment.id], [u.id for u, _ in members])
    now = now_utc()
    rows = []
    for student, _ in members:
        sub = subs.get((assignment.id, student.id))
        rows.append(
            SubmissionRow(
                student_id=student.id,
                full_name=student.full_name,
                status=class_service.submission_status(assignment, sub, now),
                submitted_at=sub.submitted_at if sub else None,
                is_late=bool(sub.is_late) if sub else False,
                grade=sub.grade if sub else None,
                feedback=sub.feedback if sub else None,
                content=sub.content if sub else None,
                attachment_url=sub.attachment_url if sub else None,
                test_attempt_id=sub.test_attempt_id if sub else None,
            )
        )
    return rows


@router.get(
    "/{class_id}/assignments/{assignment_id}/submissions", response_model=list[SubmissionRow]
)
async def list_submissions(class_id: int, assignment_id: int, user: TeacherOrAdmin, db: DbSession):
    """One row per active student, after grading tests and course homework automatically."""
    cls = await class_service.get_class_for_staff(db, class_id, user)
    assignment = await _assignment_or_404(db, cls, assignment_id)
    await class_service.sync_auto_submissions(db, assignment)
    return await _submission_rows(db, cls, assignment)


@router.put("/{class_id}/assignments/{assignment_id}/grades", response_model=list[SubmissionRow])
async def set_grades(
    class_id: int,
    assignment_id: int,
    payload: GradesUpdate,
    user: TeacherOrAdmin,
    db: DbSession,
):
    """
    Enter marks by hand; automatic grading never overwrites them. A null grade removes the
    teacher's mark (a test or course homework is then graded automatically again) and can
    carry feedback on its own. Feedback that is left out is kept.
    """
    cls = await class_service.get_class_for_staff(db, class_id, user)
    assignment = await _assignment_or_404(db, cls, assignment_id)
    await class_service.require_active_members(
        db, cls.id, [entry.student_id for entry in payload.grades]
    )
    for entry in payload.grades:
        if entry.grade is not None and entry.grade > assignment.max_score:
            raise _unprocessable(f"A grade can't be above {assignment.max_score:g}")

    subs = await class_service.submissions_for(
        db, [assignment.id], [entry.student_id for entry in payload.grades]
    )
    now = now_utc()
    auto_graded = assignment.assignment_type in AUTO_GRADED_TYPES
    back_to_auto: list[int] = []
    for entry in payload.grades:
        sub = subs.get((assignment.id, entry.student_id))
        has_feedback = "feedback" in entry.model_fields_set
        if sub is None:
            if entry.grade is None and not has_feedback:
                continue
            sub = AssignmentSubmission(
                assignment_id=assignment.id, student_id=entry.student_id, status="pending"
            )
            db.add(sub)

        if entry.grade is not None:
            # Sending an automatic mark back unchanged (e.g. with feedback) keeps it automatic
            keeps_auto = (
                sub.graded_by_id is None and sub.status == "graded" and sub.grade == entry.grade
            )
            if not keeps_auto:
                sub.grade = entry.grade
                sub.status = "graded"
                sub.graded_at = now
                sub.graded_by_id = user.id
        elif sub.graded_by_id is not None:
            sub.grade = None
            sub.graded_at = None
            sub.graded_by_id = None
            if auto_graded:
                # Forget the attempt the teacher's mark sat on; the sync below re-grades it
                sub.status = "pending"
                sub.submitted_at = None
                sub.test_attempt_id = None
                sub.is_late = False
                back_to_auto.append(entry.student_id)
            else:
                sub.status = "submitted" if sub.submitted_at else "pending"
        if has_feedback:
            sub.feedback = entry.feedback
    await db.flush()
    if back_to_auto:
        await class_service.sync_auto_submissions(db, assignment, back_to_auto)
    return await _submission_rows(db, cls, assignment)


@router.post("/{class_id}/sync", response_model=SyncResult)
async def sync_class(class_id: int, user: TeacherOrAdmin, db: DbSession):
    """Re-grade every test and course-homework assignment of the class from the attempts."""
    cls = await class_service.get_class_for_staff(db, class_id, user)
    return SyncResult(updated=await class_service.sync_auto_submissions(db, cls))


@router.get("/{class_id}/gradebook", response_model=GradebookResponse)
async def gradebook(class_id: int, user: TeacherOrAdmin, db: DbSession):
    cls = await class_service.get_class_for_staff(db, class_id, user)
    members = await class_service.active_students(db, cls.id)
    standings = await class_service.class_standings(db, cls, [u.id for u, _ in members])
    return GradebookResponse(
        weights=standings.weights,
        assignments=[
            GradebookAssignment(
                id=a.id,
                title=a.title,
                category=a.category,
                max_score=a.max_score,
                due_date=a.due_date,
            )
            for a in standings.assignments
        ],
        students=[
            GradebookStudent(
                student_id=student.id,
                full_name=student.full_name,
                cells={
                    str(aid): GradebookCell(
                        grade=cell.grade, status=cell.status, is_late=cell.is_late
                    )
                    for aid, cell in standings.students[student.id].cells.items()
                },
                category_averages=standings.students[student.id].category_averages,
                overall=standings.students[student.id].overall,
                attendance_rate=standings.students[student.id].attendance_rate,
                missing_count=standings.students[student.id].missing_count,
            )
            for student, _ in members
        ],
    )


# ===== Evaluations =====


async def _evaluation_or_404(db: AsyncSession, cls: Class, evaluation_id: int) -> StudentEvaluation:
    evaluation = await db.scalar(
        select(StudentEvaluation).where(
            StudentEvaluation.id == evaluation_id, StudentEvaluation.class_id == cls.id
        )
    )
    if evaluation is None:
        raise _not_found("Evaluation")
    return evaluation


async def _evaluation_responses(
    db: AsyncSession, evaluations: list[StudentEvaluation]
) -> list[EvaluationResponse]:
    names = await class_service.display_names(
        db, [e.student_id for e in evaluations] + [e.teacher_id for e in evaluations]
    )
    return [
        EvaluationResponse(**class_service.evaluation_fields(evaluation, names))
        for evaluation in evaluations
    ]


async def _period_taken(
    db: AsyncSession,
    class_id: int,
    student_id: int,
    period_label: str,
    exclude_id: int | None = None,
) -> bool:
    query = select(StudentEvaluation.id).where(
        StudentEvaluation.class_id == class_id,
        StudentEvaluation.student_id == student_id,
        StudentEvaluation.period_label == period_label,
    )
    if exclude_id is not None:
        query = query.where(StudentEvaluation.id != exclude_id)
    return await db.scalar(query) is not None


def _duplicate_period() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="This student already has an evaluation for that period",
    )


@router.get("/{class_id}/evaluations", response_model=list[EvaluationResponse])
async def list_evaluations(
    class_id: int, user: TeacherOrAdmin, db: DbSession, student_id: int | None = None
):
    cls = await class_service.get_class_for_staff(db, class_id, user)
    query = select(StudentEvaluation).where(StudentEvaluation.class_id == cls.id)
    if student_id is not None:
        query = query.where(StudentEvaluation.student_id == student_id)
    evaluations = await db.scalars(
        query.order_by(StudentEvaluation.created_at.desc(), StudentEvaluation.id.desc())
    )
    return await _evaluation_responses(db, list(evaluations.all()))


@router.post(
    "/{class_id}/evaluations",
    response_model=EvaluationResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_evaluation(
    class_id: int, payload: EvaluationCreate, user: TeacherOrAdmin, db: DbSession
):
    cls = await class_service.get_class_for_staff(db, class_id, user)
    await class_service.require_active_members(db, cls.id, [payload.student_id])
    if await _period_taken(db, cls.id, payload.student_id, payload.period_label):
        raise _duplicate_period()

    evaluation = StudentEvaluation(class_id=cls.id, teacher_id=user.id, **payload.model_dump())
    db.add(evaluation)
    try:
        await db.flush()
    except IntegrityError:
        raise _duplicate_period() from None
    return (await _evaluation_responses(db, [evaluation]))[0]


@router.patch("/{class_id}/evaluations/{evaluation_id}", response_model=EvaluationResponse)
async def update_evaluation(
    class_id: int,
    evaluation_id: int,
    payload: EvaluationUpdate,
    user: TeacherOrAdmin,
    db: DbSession,
):
    cls = await class_service.get_class_for_staff(db, class_id, user)
    evaluation = await _evaluation_or_404(db, cls, evaluation_id)
    changes = payload.model_dump(exclude_unset=True)
    period = changes.get("period_label")
    if period and await _period_taken(
        db, cls.id, evaluation.student_id, period, exclude_id=evaluation.id
    ):
        raise _duplicate_period()

    for field, value in changes.items():
        setattr(evaluation, field, value)
    try:
        await db.flush()
    except IntegrityError:
        raise _duplicate_period() from None
    return (await _evaluation_responses(db, [evaluation]))[0]


@router.delete("/{class_id}/evaluations/{evaluation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_evaluation(class_id: int, evaluation_id: int, user: TeacherOrAdmin, db: DbSession):
    cls = await class_service.get_class_for_staff(db, class_id, user)
    evaluation = await _evaluation_or_404(db, cls, evaluation_id)
    await db.execute(delete(StudentEvaluation).where(StudentEvaluation.id == evaluation.id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ===== Overview =====


@router.get("/{class_id}/overview", response_model=ClassOverview)
async def overview(class_id: int, user: TeacherOrAdmin, db: DbSession):
    cls = await class_service.get_class_for_staff(db, class_id, user)
    summary = await class_service.class_overview(db, cls)
    return ClassOverview(
        student_count=summary.student_count,
        lessons_completed=summary.lessons_completed,
        lessons_upcoming=summary.lessons_upcoming,
        attendance_rate=summary.attendance_rate,
        average_overall=summary.average_overall,
        homework_completion_rate=summary.homework_completion_rate,
        at_risk=[
            AtRiskStudent(student_id=student.id, full_name=student.full_name, reasons=reasons)
            for student, reasons in summary.at_risk
        ],
        upcoming_lessons=await _lesson_responses(db, cls, summary.upcoming_lessons),
    )
