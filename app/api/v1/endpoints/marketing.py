"""
The marketing team's view of students: profiles, family contacts, funnel status, notes.

Marketing and the super admin only; this is where phone numbers are visible.
"""

import csv
import io
import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import Select, and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import get_db
from app.core.deps import MarketingUser
from app.core.spreadsheet import csv_safe
from app.models import StudentProfile, Test, TestAttempt, User, UserRole
from app.models.classes import StudentEvaluation
from app.models.organization import Class, ClassStudent
from app.models.referral import TelegramUser
from app.models.student_profile import MARKETING_STATUSES, MarketingStatus
from app.schemas.classes import MarketingClass, MarketingEvaluation
from app.schemas.student_profile import (
    LabelCount,
    LeadSourceCount,
    MarketingAttempt,
    MarketingOverview,
    MarketingReferral,
    MarketingStudentDetail,
    MarketingStudentListItem,
    MarketingStudentListResponse,
    MarketingStudentUpdate,
    StatusCount,
    UniversityCount,
    WeekCount,
)
from app.services import class_service, referral_service

router = APIRouter(prefix="/marketing", tags=["Marketing"])

DbSession = Annotated[AsyncSession, Depends(get_db)]

SortKey = Literal[
    "-created_at",
    "created_at",
    "name",
    "-target_score",
    "target_score",
    "-best_score",
    "-last_contacted_at",
]

TARGET_BUCKETS = ("1500-1600", "1400-1490", "1300-1390", "1200-1290", "Below 1200", "Not set")

EXPORT_HEADER = [
    "id",
    "full_name",
    "email",
    "phone",
    "father_phone",
    "mother_phone",
    "goal",
    "target_score",
    "universities",
    "parents_goals",
    "lead_source",
    "marketing_status",
    "marketing_notes",
    "best_score",
    "attempts_count",
    "last_contacted_at",
    "created_at",
]


@dataclass
class StudentFilters:
    search: str | None
    status: MarketingStatus | None
    profile: Literal["complete", "incomplete"] | None
    min_target: int | None
    max_target: int | None
    sort: SortKey


def student_filters(
    search: str | None = None,
    status_filter: Annotated[MarketingStatus | None, Query(alias="status")] = None,
    profile: Literal["complete", "incomplete"] | None = None,
    min_target: Annotated[int | None, Query(ge=0, le=1600)] = None,
    max_target: Annotated[int | None, Query(ge=0, le=1600)] = None,
    sort: SortKey = "-created_at",
) -> StudentFilters:
    return StudentFilters(
        search=(search or "").strip() or None,
        status=status_filter,
        profile=profile,
        min_target=min_target,
        max_target=max_target,
        sort=sort,
    )


Filters = Annotated[StudentFilters, Depends(student_filters)]


def _best_full_score():
    """Best total over full tests only: a section-only attempt's total is not an SAT score."""
    return func.max(
        case(
            (
                and_(
                    TestAttempt.reading_writing_scaled_score.is_not(None),
                    TestAttempt.math_scaled_score.is_not(None),
                ),
                TestAttempt.total_score,
            )
        )
    )


def _attempt_stats():
    """Best score and attempt count per user, joined once instead of queried per student."""
    return (
        select(
            TestAttempt.user_id.label("user_id"),
            _best_full_score().label("best_score"),
            func.count(TestAttempt.id).label("attempts_count"),
        )
        .group_by(TestAttempt.user_id)
        .subquery()
    )


def _with_filters(query: Select, filters: StudentFilters) -> Select:
    """Filter a query over students (users outer-joined to student_profiles)."""
    query = query.where(User.role == UserRole.STUDENT)

    if filters.search:
        pattern = f"%{filters.search}%"
        conditions = [
            User.full_name.ilike(pattern),
            User.email.ilike(pattern),
            User.phone.ilike(pattern),
            StudentProfile.father_phone.ilike(pattern),
            StudentProfile.mother_phone.ilike(pattern),
        ]
        # Phones are stored as +998901234567, so "90 123-45" should still match
        # (only when the whole term looks like a phone, so "john2005" doesn't match phones)
        digits = re.sub(r"\D", "", filters.search)
        if re.fullmatch(r"[\d\s+\-().]+", filters.search) and len(digits) >= 3:
            conditions += [
                column.like(f"%{digits}%")
                for column in (User.phone, StudentProfile.father_phone, StudentProfile.mother_phone)
            ]
        query = query.where(or_(*conditions))

    if filters.status:
        query = query.where(func.coalesce(StudentProfile.marketing_status, "new") == filters.status)
    if filters.profile == "complete":
        query = query.where(StudentProfile.completed_at.is_not(None))
    elif filters.profile == "incomplete":
        query = query.where(StudentProfile.completed_at.is_(None))
    if filters.min_target is not None:
        query = query.where(StudentProfile.target_score >= filters.min_target)
    if filters.max_target is not None:
        query = query.where(StudentProfile.target_score <= filters.max_target)
    return query


def _students_query(filters: StudentFilters) -> Select:
    stats = _attempt_stats()
    query = _with_filters(
        select(
            User,
            StudentProfile,
            stats.c.best_score,
            func.coalesce(stats.c.attempts_count, 0),
        )
        .outerjoin(StudentProfile, StudentProfile.user_id == User.id)
        .outerjoin(stats, stats.c.user_id == User.id),
        filters,
    )
    order = {
        "-created_at": User.created_at.desc(),
        "created_at": User.created_at.asc(),
        "name": func.lower(func.coalesce(User.full_name, User.email)).asc(),
        "-target_score": StudentProfile.target_score.desc().nulls_last(),
        "target_score": StudentProfile.target_score.asc().nulls_last(),
        "-best_score": stats.c.best_score.desc().nulls_last(),
        "-last_contacted_at": StudentProfile.last_contacted_at.desc().nulls_last(),
    }[filters.sort]
    return query.order_by(order, User.id.desc())


def _item_fields(
    user: User, profile: StudentProfile | None, best_score: int | None, attempts_count: int
) -> dict:
    profile = profile or StudentProfile()  # transient, never added to the session
    return {
        "id": user.id,
        "full_name": user.full_name,
        "email": user.email,
        "phone": user.phone,
        "father_phone": profile.father_phone,
        "mother_phone": profile.mother_phone,
        "goal": profile.goal,
        "target_score": profile.target_score,
        "university_preferences": profile.university_preferences or [],
        "lead_source": profile.lead_source,
        "marketing_status": profile.marketing_status or "new",
        "profile_completed": profile.completed_at is not None,
        "best_score": best_score,
        "attempts_count": attempts_count,
        "last_contacted_at": profile.last_contacted_at,
        "created_at": user.created_at,
    }


async def _student_or_404(db: AsyncSession, user_id: int) -> User:
    user = await db.get(User, user_id)
    if not user or user.role != UserRole.STUDENT:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Student not found")
    return user


async def _profile(db: AsyncSession, user_id: int) -> StudentProfile | None:
    return await db.scalar(select(StudentProfile).where(StudentProfile.user_id == user_id))


async def _detail(db: AsyncSession, user: User) -> MarketingStudentDetail:
    profile = await _profile(db, user.id)
    best_score, attempts_count = (
        await db.execute(
            select(_best_full_score(), func.count(TestAttempt.id)).where(
                TestAttempt.user_id == user.id
            )
        )
    ).one()

    attempts = await db.execute(
        select(TestAttempt, Test.title)
        .join(Test, Test.id == TestAttempt.test_id)
        .where(TestAttempt.user_id == user.id)
        .order_by(TestAttempt.started_at.desc(), TestAttempt.id.desc())
        .limit(20)
    )

    updated_by_name = None
    if profile and profile.updated_by_id:
        editor = await db.get(User, profile.updated_by_id)
        updated_by_name = editor and (editor.full_name or editor.email)

    referral = None
    tg_user = await db.scalar(
        select(TelegramUser).where(TelegramUser.user_id == user.id).order_by(TelegramUser.id)
    )
    if tg_user:
        invites = (
            await referral_service.invite_count(db, tg_user.campaign_id, tg_user.id)
            if tg_user.campaign_id
            else 0
        )
        referral = MarketingReferral(
            tg_username=tg_user.username,
            invites_counted=invites,
            status=tg_user.referral_status,
        )

    classes, evaluations = await _class_records(db, user)

    return MarketingStudentDetail(
        **_item_fields(user, profile, best_score, attempts_count),
        parents_goals=profile.parents_goals if profile else None,
        marketing_notes=profile.marketing_notes if profile else None,
        completed_at=profile.completed_at if profile else None,
        profile_updated_at=profile.updated_at if profile else None,
        updated_by_name=updated_by_name,
        attempts=[
            MarketingAttempt(
                id=attempt.id,
                test_title=title,
                total_score=attempt.total_score,
                reading_writing_score=attempt.reading_writing_scaled_score,
                math_score=attempt.math_scaled_score,
                status=attempt.status,
                completed_at=attempt.completed_at,
            )
            for attempt, title in attempts
        ],
        referral=referral,
        classes=classes,
        evaluations=evaluations,
    )


async def _class_records(
    db: AsyncSession, user: User
) -> tuple[list[MarketingClass], list[MarketingEvaluation]]:
    """The student's classes with how they are doing, and every evaluation written about them."""
    classes = (
        await db.scalars(
            select(Class)
            .join(ClassStudent, ClassStudent.class_id == Class.id)
            .where(ClassStudent.student_id == user.id, ClassStudent.is_active.is_(True))
            .options(selectinload(Class.teacher))
            .order_by(Class.name, Class.id)
        )
    ).all()
    standings = await class_service.class_standings_many(db, classes, [user.id])
    class_items = []
    for cls in classes:
        standing = standings[cls.id].students[user.id]
        class_items.append(
            MarketingClass(
                class_id=cls.id,
                class_name=cls.name,
                teacher_name=cls.teacher.full_name if cls.teacher else None,
                attendance_rate=standing.attendance_rate,
                overall=standing.overall,
            )
        )

    rows = (
        await db.execute(
            select(StudentEvaluation, Class.name)
            .join(Class, Class.id == StudentEvaluation.class_id)
            .where(StudentEvaluation.student_id == user.id)
            .order_by(StudentEvaluation.created_at.desc(), StudentEvaluation.id.desc())
        )
    ).all()
    return class_items, await _evaluations(db, rows)


async def _evaluations(
    db: AsyncSession, rows: list[tuple[StudentEvaluation, str]]
) -> list[MarketingEvaluation]:
    names = await class_service.display_names(
        db, [e.student_id for e, _ in rows] + [e.teacher_id for e, _ in rows]
    )
    return [
        MarketingEvaluation(**class_service.evaluation_fields(evaluation, names), class_name=name)
        for evaluation, name in rows
    ]


def _as_utc(value: datetime) -> datetime:
    # SQLite hands back naive datetimes; they were stored as UTC
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _target_bucket(score: int | None) -> str:
    if score is None:
        return "Not set"
    if score >= 1500:
        return "1500-1600"
    if score >= 1400:
        return "1400-1490"
    if score >= 1300:
        return "1300-1390"
    if score >= 1200:
        return "1200-1290"
    return "Below 1200"


@router.get("/overview", response_model=MarketingOverview)
async def overview(_: MarketingUser, db: DbSession):
    now = datetime.now(UTC)
    students = (
        select(User.id)
        .select_from(User)
        .outerjoin(StudentProfile, StudentProfile.user_id == User.id)
        .where(User.role == UserRole.STUDENT)
    )

    async def count(query: Select) -> int:
        return await db.scalar(select(func.count()).select_from(query.subquery())) or 0

    total = await count(students)
    completed = await count(students.where(StudentProfile.completed_at.is_not(None)))
    new_7d = await count(students.where(User.created_at >= now - timedelta(days=7)))
    with_attempts = await db.scalar(
        select(func.count(func.distinct(TestAttempt.user_id)))
        .join(User, User.id == TestAttempt.user_id)
        .where(User.role == UserRole.STUDENT)
    )
    avg_target = await db.scalar(
        select(func.avg(StudentProfile.target_score))
        .join(User, User.id == StudentProfile.user_id)
        .where(User.role == UserRole.STUDENT)
    )

    # Group on the raw columns and label in Python: Postgres rejects GROUP BY on an
    # expression with bound parameters (e.g. coalesce(status, 'new')).
    def grouped(column):
        return (
            select(column, func.count())
            .select_from(User)
            .outerjoin(StudentProfile, StudentProfile.user_id == User.id)
            .where(User.role == UserRole.STUDENT)
            .group_by(column)
        )

    statuses: Counter[str] = Counter()
    for value, n in await db.execute(grouped(StudentProfile.marketing_status)):
        statuses[value or "new"] += n

    buckets: Counter[str] = Counter()
    for score, n in await db.execute(grouped(StudentProfile.target_score)):
        buckets[_target_bucket(score)] += n

    sources: Counter[str] = Counter()
    for value, n in await db.execute(grouped(StudentProfile.lead_source)):
        sources[value or "unknown"] += n

    # JSON lists can't be unnested portably (SQLite and Postgres), so count them here
    universities: Counter[str] = Counter()
    spellings: dict[str, str] = {}
    for names in await db.scalars(
        select(StudentProfile.university_preferences)
        .join(User, User.id == StudentProfile.user_id)
        .where(User.role == UserRole.STUDENT)
    ):
        for name in names or []:
            key = name.strip().casefold()
            if key:
                spellings.setdefault(key, name.strip())
                universities[key] += 1
    top_universities = sorted(universities.items(), key=lambda item: (-item[1], item[0]))[:10]

    today = now.date()
    this_week = today - timedelta(days=today.weekday())
    weeks = [this_week - timedelta(weeks=i) for i in range(7, -1, -1)]
    signups: Counter[date] = Counter()
    for created_at in await db.scalars(
        select(User.created_at).where(
            User.role == UserRole.STUDENT,
            User.created_at >= datetime.combine(weeks[0], time.min, tzinfo=UTC),
        )
    ):
        day = _as_utc(created_at).date()
        signups[day - timedelta(days=day.weekday())] += 1

    return MarketingOverview(
        total_students=total,
        profiles_completed=completed,
        completion_rate=round(completed / total, 3) if total else 0.0,
        new_students_7d=new_7d,
        students_with_attempts=with_attempts or 0,
        avg_target_score=round(avg_target) if avg_target is not None else None,
        status_funnel=[StatusCount(status=s, count=statuses[s]) for s in MARKETING_STATUSES],
        target_buckets=[LabelCount(label=b, count=buckets[b]) for b in TARGET_BUCKETS],
        top_universities=[
            UniversityCount(name=spellings[key], count=n) for key, n in top_universities
        ],
        lead_sources=[
            LeadSourceCount(source=source, count=n) for source, n in sources.most_common()
        ],
        signups_by_week=[WeekCount(week_start=week, count=signups[week]) for week in weeks],
    )


@router.get("/students", response_model=MarketingStudentListResponse)
async def list_students(
    filters: Filters,
    _: MarketingUser,
    db: DbSession,
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
):
    total = (
        await db.scalar(
            _with_filters(
                select(func.count(User.id)).outerjoin(
                    StudentProfile, StudentProfile.user_id == User.id
                ),
                filters,
            )
        )
        or 0
    )
    rows = await db.execute(
        _students_query(filters).offset((page - 1) * page_size).limit(page_size)
    )
    return MarketingStudentListResponse(
        items=[MarketingStudentListItem(**_item_fields(*row)) for row in rows],
        total=total,
        page=page,
        page_size=page_size,
        total_pages=(total + page_size - 1) // page_size,
    )


# Declared before /students/{user_id} so "export.csv" isn't read as an id
@router.get("/students/export.csv")
async def export_students(filters: Filters, _: MarketingUser, db: DbSession):
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(EXPORT_HEADER)
    for user, profile, best_score, attempts_count in await db.execute(_students_query(filters)):
        item = _item_fields(user, profile, best_score, attempts_count)
        writer.writerow(
            [
                user.id,
                csv_safe(user.full_name),
                csv_safe(user.email),
                csv_safe(item["phone"]),
                csv_safe(item["father_phone"]),
                csv_safe(item["mother_phone"]),
                csv_safe(item["goal"]),
                item["target_score"] if item["target_score"] is not None else "",
                csv_safe("; ".join(item["university_preferences"])),
                csv_safe(profile.parents_goals if profile else None),
                item["lead_source"] or "",
                item["marketing_status"],
                csv_safe(profile.marketing_notes if profile else None),
                best_score if best_score is not None else "",
                attempts_count,
                item["last_contacted_at"].isoformat() if item["last_contacted_at"] else "",
                user.created_at.isoformat() if user.created_at else "",
            ]
        )

    return Response(
        content="\ufeff" + buffer.getvalue(),  # BOM so Excel reads UTF-8
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="students.csv"'},
    )


@router.get("/students/{user_id}", response_model=MarketingStudentDetail)
async def get_student(user_id: int, _: MarketingUser, db: DbSession):
    user = await _student_or_404(db, user_id)
    return await _detail(db, user)


@router.patch("/students/{user_id}", response_model=MarketingStudentDetail)
async def update_student(
    user_id: int, data: MarketingStudentUpdate, marketer: MarketingUser, db: DbSession
):
    """Partial edit: unlike the student's own form it needs no parent phone."""
    user = await _student_or_404(db, user_id)
    changes = data.model_dump(exclude_unset=True)
    if "phone" in changes:
        user.phone = changes.pop("phone")

    profile = await _profile(db, user.id)
    if profile is None:
        profile = StudentProfile(user_id=user.id)
        db.add(profile)
    for field, value in changes.items():
        setattr(profile, field, value)
    profile.updated_by_id = marketer.id
    await db.flush()

    return await _detail(db, user)


@router.post(
    "/students/{user_id}/evaluations/{evaluation_id}/share",
    response_model=MarketingEvaluation,
)
async def share_evaluation(
    user_id: int, evaluation_id: int, marketer: MarketingUser, db: DbSession
):
    """Record that a teacher's evaluation of this student was passed on to the parents."""
    user = await _student_or_404(db, user_id)
    row = (
        await db.execute(
            select(StudentEvaluation, Class.name)
            .join(Class, Class.id == StudentEvaluation.class_id)
            .where(StudentEvaluation.id == evaluation_id, StudentEvaluation.student_id == user.id)
        )
    ).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Evaluation not found")
    evaluation, class_name = row
    evaluation.shared_with_parents_at = datetime.now(UTC)
    evaluation.shared_with_parents_by_id = marketer.id
    await db.flush()
    return (await _evaluations(db, [(evaluation, class_name)]))[0]
