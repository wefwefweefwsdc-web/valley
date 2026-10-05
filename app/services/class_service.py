"""
Class teaching rules shared by the teacher, student and marketing endpoints: who may open a class,
grading test and course-homework assignments from the student's own attempts, submission status,
the gradebook, attendance rate and the at-risk flags.

SQLite (tests) hands back naive datetimes; every comparison goes through `as_utc` first.
"""

from collections import defaultdict
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from fastapi import HTTPException, status
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.deps import is_admin
from app.models.classes import (
    AUTO_GRADED_TYPES,
    ClassLesson,
    LessonAttendance,
    StudentEvaluation,
)
from app.models.courses import HomeworkAttempt
from app.models.enums import AttemptStatus
from app.models.organization import (
    Assignment,
    AssignmentSubmission,
    Class,
    ClassStudent,
    Organization,
)
from app.models.test import TestAttempt
from app.models.user import User

DEFAULT_ORG_NAME = "SAT VALLEY"
DEFAULT_ORG_SLUG = "sat-valley"

DEFAULT_WEIGHTS: dict[str, float] = {
    "homework": 30,
    "quiz": 20,
    "classwork": 10,
    "participation": 10,
    "mock_test": 20,
    "exam": 10,
}
SAT_MAX_SCORE = 1600

AT_RISK_ATTENDANCE = 0.75
AT_RISK_OVERALL = 60
AT_RISK_MISSING = 2


def as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def now_utc() -> datetime:
    return datetime.now(UTC)


def effective_weights(cls: Class) -> dict[str, float]:
    return {**DEFAULT_WEIGHTS, **(cls.grading_weights or {})}


# ===== Organization and access =====


async def get_or_create_default_org(session: AsyncSession) -> Organization:
    """The one organization every class belongs to, created on first use."""
    query = select(Organization).where(Organization.slug == DEFAULT_ORG_SLUG)
    org = await session.scalar(query)
    if org is not None:
        return org
    try:
        async with session.begin_nested():
            org = Organization(
                name=DEFAULT_ORG_NAME, slug=DEFAULT_ORG_SLUG, org_type="learning_center"
            )
            session.add(org)
    except IntegrityError:
        # Another request created it first
        org = (await session.scalars(query)).one()
    return org


async def get_class_for_staff(session: AsyncSession, class_id: int, user: User) -> Class:
    """
    A class the caller teaches, or any class for admins. Anything else is a 404 so a teacher
    can't learn which other classes exist.
    """
    cls = await session.scalar(
        select(Class).where(Class.id == class_id).options(selectinload(Class.teacher))
    )
    if cls is None or (not is_admin(user) and cls.teacher_id != user.id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Class not found")
    return cls


async def get_class_for_member(session: AsyncSession, class_id: int, user: User) -> Class:
    """An active class the caller is an active student of (404 otherwise)."""
    cls = await session.scalar(
        select(Class)
        .join(ClassStudent, ClassStudent.class_id == Class.id)
        .where(
            Class.id == class_id,
            Class.is_active.is_(True),
            ClassStudent.student_id == user.id,
            ClassStudent.is_active.is_(True),
        )
        .options(selectinload(Class.teacher))
    )
    if cls is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Class not found")
    return cls


async def active_students(session: AsyncSession, class_id: int) -> list[tuple[User, ClassStudent]]:
    """Active members of a class, by name."""
    rows = await session.execute(
        select(User, ClassStudent)
        .join(ClassStudent, ClassStudent.student_id == User.id)
        .where(ClassStudent.class_id == class_id, ClassStudent.is_active.is_(True))
        .order_by(func.lower(func.coalesce(User.full_name, User.email)), User.id)
    )
    return [(user, membership) for user, membership in rows.all()]


async def active_student_ids(session: AsyncSession, class_id: int) -> list[int]:
    rows = await session.scalars(
        select(ClassStudent.student_id).where(
            ClassStudent.class_id == class_id, ClassStudent.is_active.is_(True)
        )
    )
    return list(rows.all())


async def require_active_members(
    session: AsyncSession, class_id: int, student_ids: Iterable[int]
) -> None:
    """422 unless every id is an active student of the class."""
    wanted = set(student_ids)
    if not wanted:
        return
    found = set(await active_student_ids(session, class_id))
    outsiders = sorted(wanted - found)
    if outsiders:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Not active students of this class: {', '.join(map(str, outsiders))}",
        )


# ===== Automatic grading =====


def _test_grade(total_score: int, max_score: float) -> float:
    if max_score == SAT_MAX_SCORE:
        return float(total_score)
    return round(total_score / SAT_MAX_SCORE * max_score, 1)


@dataclass
class _AutoResult:
    grade: float
    submitted_at: datetime
    test_attempt_id: int | None


def _best(candidates: list[tuple[float, datetime, int | None]]) -> _AutoResult | None:
    """Highest grade; on a tie, the attempt finished first."""
    if not candidates:
        return None
    grade, finished, attempt_id = max(candidates, key=lambda c: (c[0], -c[1].timestamp()))
    return _AutoResult(grade=grade, submitted_at=finished, test_attempt_id=attempt_id)


def _auto_graded(assignment: Assignment) -> bool:
    if assignment.assignment_type == "test":
        return assignment.test_id is not None
    if assignment.assignment_type == "course_homework":
        return assignment.course_topic_id is not None
    return False


async def sync_auto_submissions(
    session: AsyncSession,
    target: Class | Sequence[Class] | Assignment,
    student_ids: Collection[int] | None = None,
) -> int:
    """
    Grade test and course-homework assignments from the students' own attempts: for a test,
    the best completed attempt started on or after the assignment was set; for course homework,
    the best completed homework attempt on the topic. A mark a teacher entered by hand
    (graded_by_id set) is never touched. Returns how many submissions changed.

    Several classes at once need `student_ids` (students of every one of them).
    """
    if isinstance(target, Assignment):
        class_ids = [target.class_id] if target.class_id is not None else []
        assignments = [target] if _auto_graded(target) else []
    else:
        class_ids = [target.id] if isinstance(target, Class) else [cls.id for cls in target]
        rows = await session.scalars(
            select(Assignment).where(
                Assignment.class_id.in_(class_ids),
                Assignment.assignment_type.in_(AUTO_GRADED_TYPES),
            )
        )
        assignments = [a for a in rows.all() if _auto_graded(a)]
    if not assignments or not class_ids:
        return 0

    if student_ids is None:
        if len(class_ids) != 1:
            raise ValueError("student_ids is required when syncing several classes")
        student_ids = await active_student_ids(session, class_ids[0])
    student_ids = list(student_ids)
    if not student_ids:
        return 0

    assignment_ids = [a.id for a in assignments]
    existing = {
        (sub.assignment_id, sub.student_id): sub
        for sub in (
            await session.scalars(
                select(AssignmentSubmission).where(
                    AssignmentSubmission.assignment_id.in_(assignment_ids),
                    AssignmentSubmission.student_id.in_(student_ids),
                )
            )
        ).all()
    }

    test_ids = {a.test_id for a in assignments if a.assignment_type == "test"}
    test_attempts: dict[tuple[int, int], list[tuple[int, int, datetime, datetime]]] = defaultdict(
        list
    )
    if test_ids:
        rows = await session.execute(
            select(
                TestAttempt.id,
                TestAttempt.user_id,
                TestAttempt.test_id,
                TestAttempt.total_score,
                TestAttempt.started_at,
                TestAttempt.completed_at,
            ).where(
                TestAttempt.test_id.in_(test_ids),
                TestAttempt.user_id.in_(student_ids),
                TestAttempt.status == AttemptStatus.COMPLETED,
                TestAttempt.total_score.is_not(None),
            )
        )
        for attempt_id, user_id, test_id, score, started, completed in rows.all():
            started = as_utc(started)
            test_attempts[(test_id, user_id)].append(
                (attempt_id, score, started, as_utc(completed) or started)
            )

    topic_ids = {a.course_topic_id for a in assignments if a.assignment_type == "course_homework"}
    homework_attempts: dict[tuple[int, int], list[tuple[int, int, datetime]]] = defaultdict(list)
    if topic_ids:
        rows = await session.execute(
            select(
                HomeworkAttempt.user_id,
                HomeworkAttempt.topic_id,
                HomeworkAttempt.score_correct,
                HomeworkAttempt.score_total,
                HomeworkAttempt.completed_at,
            ).where(
                HomeworkAttempt.topic_id.in_(topic_ids),
                HomeworkAttempt.user_id.in_(student_ids),
                HomeworkAttempt.completed_at.is_not(None),
                HomeworkAttempt.score_total > 0,
            )
        )
        for user_id, topic_id, correct, total, completed in rows.all():
            homework_attempts[(topic_id, user_id)].append((correct or 0, total, as_utc(completed)))

    updated = 0
    try:
        async with session.begin_nested():
            for assignment in assignments:
                set_at = as_utc(assignment.created_at) or now_utc()
                due = as_utc(assignment.due_date)
                for student_id in student_ids:
                    sub = existing.get((assignment.id, student_id))
                    if sub is not None and sub.graded_by_id is not None:
                        continue  # a teacher's own mark wins

                    if assignment.assignment_type == "test":
                        best = _best(
                            [
                                (_test_grade(score, assignment.max_score), finished, attempt_id)
                                for attempt_id, score, started, finished in test_attempts[
                                    (assignment.test_id, student_id)
                                ]
                                if started >= set_at
                            ]
                        )
                    else:
                        best = _best(
                            [
                                (round(correct / total * assignment.max_score, 1), finished, None)
                                for correct, total, finished in homework_attempts[
                                    (assignment.course_topic_id, student_id)
                                ]
                            ]
                        )

                    if best is None:
                        # An automatic mark whose attempt no longer qualifies (e.g. the teacher
                        # linked a different test) is withdrawn
                        if sub is not None and sub.status == "graded" and sub.grade is not None:
                            sub.grade = None
                            sub.status = "pending"
                            sub.submitted_at = None
                            sub.graded_at = None
                            sub.is_late = False
                            sub.test_attempt_id = None
                            updated += 1
                        continue

                    is_late = due is not None and best.submitted_at > due
                    if sub is None:
                        sub = AssignmentSubmission(
                            assignment_id=assignment.id, student_id=student_id
                        )
                        session.add(sub)
                    elif (
                        sub.status == "graded"
                        and sub.grade == best.grade
                        and as_utc(sub.submitted_at) == best.submitted_at
                        and sub.is_late == is_late
                        and sub.test_attempt_id == best.test_attempt_id
                    ):
                        continue
                    sub.status = "graded"
                    sub.grade = best.grade
                    sub.submitted_at = best.submitted_at
                    sub.graded_at = best.submitted_at
                    sub.is_late = is_late
                    sub.test_attempt_id = best.test_attempt_id
                    updated += 1
    except IntegrityError:
        # A concurrent sync inserted the same rows; its result is as good as ours
        return 0
    return updated


# ===== Submission status and the gradebook =====


def submission_status(
    assignment: Assignment, sub: AssignmentSubmission | None, now: datetime | None = None
) -> str:
    """graded / submitted are stored; missing / pending are worked out from the due date."""
    if sub is not None:
        if sub.grade is not None:
            return "graded"
        if sub.submitted_at is not None:
            return "submitted"
    due = as_utc(assignment.due_date)
    if assignment.is_published and due is not None and due < (now or now_utc()):
        return "missing"
    return "pending"


def _by_due_date(assignment: Assignment) -> tuple:
    """Undated last, otherwise by due date, then creation."""
    return (assignment.due_date is None, as_utc(assignment.due_date) or now_utc(), assignment.id)


async def published_assignments(session: AsyncSession, class_id: int) -> list[Assignment]:
    """Published assignments of a class, by due date (undated last), then creation."""
    return (await _published_by_class(session, [class_id]))[class_id]


async def _published_by_class(
    session: AsyncSession, class_ids: Collection[int]
) -> dict[int, list[Assignment]]:
    by_class: dict[int, list[Assignment]] = {class_id: [] for class_id in class_ids}
    rows = await session.scalars(
        select(Assignment).where(
            Assignment.class_id.in_(list(class_ids)), Assignment.is_published.is_(True)
        )
    )
    for assignment in rows.all():
        by_class[assignment.class_id].append(assignment)
    return {class_id: sorted(items, key=_by_due_date) for class_id, items in by_class.items()}


async def submissions_for(
    session: AsyncSession, assignment_ids: Collection[int], student_ids: Collection[int]
) -> dict[tuple[int, int], AssignmentSubmission]:
    if not assignment_ids or not student_ids:
        return {}
    rows = await session.scalars(
        select(AssignmentSubmission).where(
            AssignmentSubmission.assignment_id.in_(list(assignment_ids)),
            AssignmentSubmission.student_id.in_(list(student_ids)),
        )
    )
    return {(sub.assignment_id, sub.student_id): sub for sub in rows.all()}


def _rate(attended: int, absent: int) -> float | None:
    total = attended + absent
    return round(attended / total, 3) if total else None


async def attendance_counts(
    session: AsyncSession, class_id: int, student_ids: Collection[int]
) -> dict[int, dict[str, int]]:
    """Marks per student over completed lessons: {student_id: {status: count}}."""
    return (await _attendance_by_class(session, [class_id], student_ids))[class_id]


async def _attendance_by_class(
    session: AsyncSession, class_ids: Collection[int], student_ids: Collection[int]
) -> dict[int, dict[int, dict[str, int]]]:
    counts: dict[int, dict[int, dict[str, int]]] = {
        class_id: defaultdict(lambda: defaultdict(int)) for class_id in class_ids
    }
    if not class_ids or not student_ids:
        return counts
    rows = await session.execute(
        select(
            ClassLesson.class_id,
            LessonAttendance.student_id,
            LessonAttendance.status,
            func.count(),
        )
        .join(ClassLesson, ClassLesson.id == LessonAttendance.lesson_id)
        .where(
            ClassLesson.class_id.in_(list(class_ids)),
            ClassLesson.status == "completed",
            LessonAttendance.student_id.in_(list(student_ids)),
        )
        .group_by(ClassLesson.class_id, LessonAttendance.student_id, LessonAttendance.status)
    )
    for class_id, student_id, mark, n in rows.all():
        counts[class_id][student_id][mark] += n
    return counts


def attendance_rate(marks: dict[str, int]) -> float | None:
    """(present + late) / (present + late + absent); excused lessons don't count either way."""
    attended = marks.get("present", 0) + marks.get("late", 0)
    return _rate(attended, marks.get("absent", 0))


@dataclass
class Cell:
    grade: float | None
    status: str
    is_late: bool


@dataclass
class Standing:
    """One student's marks in one class."""

    cells: dict[int, Cell] = field(default_factory=dict)
    category_averages: dict[str, float] = field(default_factory=dict)
    overall: float | None = None
    attendance_rate: float | None = None
    missing_count: int = 0


def overall_score(averages: dict[str, float], weights: dict[str, float]) -> float | None:
    """Weighted mean over the categories that have marks, the weights scaled to add up."""
    used = {cat: weights.get(cat, 0) for cat in averages}
    total = sum(used.values())
    if total <= 0:
        return None
    return round(sum(averages[cat] * w for cat, w in used.items()) / total, 1)


def build_standing(
    assignments: list[Assignment],
    subs: dict[tuple[int, int], AssignmentSubmission],
    student_id: int,
    weights: dict[str, float],
    marks: dict[str, int],
    now: datetime,
) -> Standing:
    standing = Standing(attendance_rate=attendance_rate(marks))
    by_category: dict[str, list[float]] = defaultdict(list)
    for assignment in assignments:
        sub = subs.get((assignment.id, student_id))
        state = submission_status(assignment, sub, now)
        standing.cells[assignment.id] = Cell(
            grade=sub.grade if sub is not None else None,
            status=state,
            is_late=bool(sub.is_late) if sub is not None else False,
        )
        if state == "graded" and assignment.max_score:
            by_category[assignment.category].append(sub.grade / assignment.max_score * 100)
        elif state == "missing":
            by_category[assignment.category].append(0.0)
            standing.missing_count += 1
    raw = {cat: sum(values) / len(values) for cat, values in by_category.items()}
    standing.category_averages = {cat: round(avg, 1) for cat, avg in raw.items()}
    standing.overall = overall_score(raw, weights)
    return standing


@dataclass
class ClassStandings:
    weights: dict[str, float]
    assignments: list[Assignment]
    submissions: dict[tuple[int, int], AssignmentSubmission]
    marks: dict[int, dict[str, int]]
    students: dict[int, Standing]


async def class_standings(
    session: AsyncSession, cls: Class, student_ids: Collection[int], sync: bool = True
) -> ClassStandings:
    """Gradebook numbers for the given students (published assignments only)."""
    return (await class_standings_many(session, [cls], student_ids, sync))[cls.id]


async def class_standings_many(
    session: AsyncSession,
    classes: Sequence[Class],
    student_ids: Collection[int],
    sync: bool = True,
) -> dict[int, ClassStandings]:
    """
    `class_standings` for several classes in a fixed number of queries, e.g. every class of one
    student. The students should belong to every class given.
    """
    if not classes:
        return {}
    student_ids = list(student_ids)
    class_ids = [cls.id for cls in classes]
    await complete_started_lessons(session, class_ids)
    if sync:
        await sync_auto_submissions(session, classes, student_ids)
    now = now_utc()
    assignments = await _published_by_class(session, class_ids)
    subs = await submissions_for(
        session, [a.id for items in assignments.values() for a in items], student_ids
    )
    marks = await _attendance_by_class(session, class_ids, student_ids)

    standings = {}
    for cls in classes:
        weights = effective_weights(cls)
        class_assignments = assignments[cls.id]
        class_subs = {
            (a.id, student_id): subs[(a.id, student_id)]
            for a in class_assignments
            for student_id in student_ids
            if (a.id, student_id) in subs
        }
        class_marks = marks[cls.id]
        standings[cls.id] = ClassStandings(
            weights=weights,
            assignments=class_assignments,
            submissions=class_subs,
            marks=class_marks,
            students={
                student_id: build_standing(
                    class_assignments,
                    class_subs,
                    student_id,
                    weights,
                    class_marks.get(student_id, {}),
                    now,
                )
                for student_id in student_ids
            },
        )
    return standings


def at_risk_reasons(standing: Standing) -> list[str]:
    reasons = []
    if standing.attendance_rate is not None and standing.attendance_rate < AT_RISK_ATTENDANCE:
        reasons.append(f"Low attendance ({round(standing.attendance_rate * 100)}%)")
    if standing.overall is not None and standing.overall < AT_RISK_OVERALL:
        reasons.append(f"Low average ({standing.overall:g}%)")
    if standing.missing_count >= AT_RISK_MISSING:
        reasons.append(f"{standing.missing_count} missing assignments")
    return reasons


# ===== Lessons =====


async def complete_started_lessons(session: AsyncSession, class_ids: Collection[int]) -> None:
    """
    A scheduled lesson with attendance marks counts as completed once it has started. Marking
    attendance completes a lesson under way; this catches marks taken before the start time.
    """
    if not class_ids:
        return
    await session.execute(
        update(ClassLesson)
        .where(
            ClassLesson.class_id.in_(list(class_ids)),
            ClassLesson.status == "scheduled",
            ClassLesson.starts_at <= now_utc(),
            select(LessonAttendance.id)
            .where(LessonAttendance.lesson_id == ClassLesson.id)
            .exists(),
        )
        .values(status="completed")
    )


async def lesson_attendance_summary(
    session: AsyncSession, lesson_ids: Collection[int], student_ids: Collection[int]
) -> dict[int, dict[str, int]]:
    """Per lesson: how many active students were marked present / absent / late / excused,
    and how many are still unmarked."""
    counts: dict[int, dict[str, int]] = {
        lesson_id: {"present": 0, "absent": 0, "late": 0, "excused": 0, "unmarked": 0}
        for lesson_id in lesson_ids
    }
    if not lesson_ids:
        return counts
    if student_ids:
        rows = await session.execute(
            select(LessonAttendance.lesson_id, LessonAttendance.status, func.count())
            .where(
                LessonAttendance.lesson_id.in_(list(lesson_ids)),
                LessonAttendance.student_id.in_(list(student_ids)),
            )
            .group_by(LessonAttendance.lesson_id, LessonAttendance.status)
        )
        for lesson_id, mark, n in rows.all():
            if mark in counts[lesson_id]:
                counts[lesson_id][mark] += n
    for lesson_counts in counts.values():
        marked = sum(lesson_counts.values())
        lesson_counts["unmarked"] = max(len(student_ids) - marked, 0)
    return counts


# ===== Overview =====


@dataclass
class Overview:
    student_count: int
    lessons_completed: int
    lessons_upcoming: int
    attendance_rate: float | None
    average_overall: float | None
    homework_completion_rate: float | None
    at_risk: list[tuple[User, list[str]]]
    upcoming_lessons: list[ClassLesson]


async def class_overview(session: AsyncSession, cls: Class) -> Overview:
    now = now_utc()
    members = await active_students(session, cls.id)
    student_ids = [user.id for user, _ in members]
    standings = await class_standings(session, cls, student_ids)

    lessons = (
        await session.scalars(select(ClassLesson).where(ClassLesson.class_id == cls.id))
    ).all()
    upcoming = sorted(
        (
            lesson
            for lesson in lessons
            if lesson.status == "scheduled" and as_utc(lesson.starts_at) >= now
        ),
        key=lambda lesson: (as_utc(lesson.starts_at), lesson.id),
    )

    attended = sum(m.get("present", 0) + m.get("late", 0) for m in standings.marks.values())
    absent = sum(m.get("absent", 0) for m in standings.marks.values())

    overalls = [s.overall for s in standings.students.values() if s.overall is not None]

    done = missing = 0
    for assignment in standings.assignments:
        if assignment.category != "homework":
            continue
        for student_id in student_ids:
            state = standings.students[student_id].cells[assignment.id].status
            if state in ("submitted", "graded"):
                done += 1
            elif state == "missing":
                missing += 1

    at_risk = []
    for user, _ in members:
        reasons = at_risk_reasons(standings.students[user.id])
        if reasons:
            at_risk.append((user, reasons))

    return Overview(
        student_count=len(members),
        lessons_completed=sum(1 for lesson in lessons if lesson.status == "completed"),
        lessons_upcoming=len(upcoming),
        attendance_rate=_rate(attended, absent),
        average_overall=round(sum(overalls) / len(overalls), 1) if overalls else None,
        homework_completion_rate=_rate(done, missing),
        at_risk=at_risk,
        upcoming_lessons=upcoming[:5],
    )


# ===== Names and evaluations =====


async def display_names(
    session: AsyncSession, user_ids: Iterable[int | None], email_fallback: bool = True
) -> dict[int, str | None]:
    """
    {user id: full name, or email when there is no name}. No phone numbers. Pages students see
    pass `email_fallback=False` so a teacher's email never reaches them.
    """
    ids = {user_id for user_id in user_ids if user_id is not None}
    if not ids:
        return {}
    rows = await session.execute(
        select(User.id, User.full_name, User.email).where(User.id.in_(ids))
    )
    return {
        user_id: full_name or (email if email_fallback else None)
        for user_id, full_name, email in rows.all()
    }


def evaluation_fields(evaluation: StudentEvaluation, names: dict[int, str | None]) -> dict:
    """Every column of an evaluation plus the student's and teacher's names."""
    data = {
        column.key: getattr(evaluation, column.key)
        for column in StudentEvaluation.__table__.columns
    }
    data["student_name"] = names.get(evaluation.student_id)
    data["teacher_name"] = names.get(evaluation.teacher_id) if evaluation.teacher_id else None
    return data
