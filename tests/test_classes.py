"""
Tests for classes: access rules, roster, lessons and attendance, assignments with automatic and
manual grading, the gradebook, evaluations, the student's own view and the marketing additions.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import create_access_token
from app.middleware import rate_limit
from app.models import (
    Assignment,
    AssignmentSubmission,
    Course,
    CourseTopic,
    HomeworkAttempt,
    HomeworkPool,
    Question,
    StudentProfile,
    Test,
    TestAttempt,
    User,
)
from app.models.classes import ClassLesson, LessonAttendance, StudentEvaluation
from app.models.enums import AttemptStatus, TestType, UserRole
from app.models.organization import Class, Organization, OrganizationMember
from tests.conftest import auth_headers

# Every student and parent phone in these tests; none may leak out of /classes or /my/classes
PHONES = ("+998901110001", "+998901110002", "+998901110003", "+998901110004", "+998907770001")


def iso(value: datetime) -> str:
    return value.isoformat()


def ago(**delta) -> datetime:
    return datetime.now(UTC) - timedelta(**delta)


def ahead(**delta) -> datetime:
    return datetime.now(UTC) + timedelta(**delta)


def token_for(user: User) -> str:
    return create_access_token(subject=user.id, additional_claims={"role": user.role.value})


@pytest.fixture(autouse=True)
def no_redis(monkeypatch):
    """Rate limiting fails open without Redis; skip the slow connection attempt per request."""

    def _down():
        raise ConnectionError("redis is down")

    monkeypatch.setattr(rate_limit, "get_redis", _down)


@pytest_asyncio.fixture
async def session(db_session: AsyncSession) -> AsyncSession:
    # Production sessions don't autoflush; make the tests just as strict
    db_session.sync_session.autoflush = False
    return db_session


async def make_user(
    session: AsyncSession, email: str, role: UserRole = UserRole.STUDENT, **fields
) -> User:
    user = User(
        email=email,
        password_hash="x",
        full_name=fields.pop("full_name", email.split("@")[0].title()),
        role=role,
        is_active=True,
        is_verified=True,
        **fields,
    )
    session.add(user)
    await session.flush()
    return user


class Api:
    """Calls the API as a given user and checks that class pages never show a phone number."""

    def __init__(self, client: AsyncClient):
        self.client = client

    async def __call__(self, method: str, url: str, user: User, **kwargs) -> Response:
        response = await self.client.request(
            method, f"/api/v1{url}", headers=auth_headers(token_for(user)), **kwargs
        )
        if url.startswith(("/classes", "/my/classes")):
            for phone in PHONES:
                assert phone not in response.text, f"{phone} leaked from {method} {url}"
        return response


@pytest.fixture
def api(client: AsyncClient) -> Api:
    return Api(client)


@pytest_asyncio.fixture
async def people(session: AsyncSession) -> SimpleNamespace:
    teacher = await make_user(session, "teacher@x.com", UserRole.TEACHER, full_name="Tina Teacher")
    other = await make_user(session, "other@x.com", UserRole.TEACHER, full_name="Oscar Other")
    admin = await make_user(session, "admin@x.com", UserRole.ADMIN, full_name="Ada Admin")
    marketer = await make_user(session, "mkt@x.com", UserRole.MARKETING)
    s1 = await make_user(session, "alice@x.com", full_name="Alice Student", phone=PHONES[0])
    s2 = await make_user(session, "bob@x.com", full_name="Bob Student", phone=PHONES[1])
    s3 = await make_user(session, "cara@x.com", full_name="Cara Student", phone=PHONES[2])
    outsider = await make_user(session, "stan@x.com", full_name="Stan Outsider", phone=PHONES[3])
    session.add(StudentProfile(user_id=s1.id, father_phone=PHONES[4], mother_phone=PHONES[3]))
    await session.commit()
    return SimpleNamespace(
        teacher=teacher,
        other=other,
        admin=admin,
        marketer=marketer,
        s1=s1,
        s2=s2,
        s3=s3,
        outsider=outsider,
    )


@pytest_asyncio.fixture
async def class_id(api: Api, people) -> int:
    """Tina's class with Alice, Bob and Cara."""
    response = await api("POST", "/classes", people.teacher, json={"name": "SAT Morning"})
    assert response.status_code == 201, response.text
    cid = response.json()["id"]
    response = await api(
        "POST",
        f"/classes/{cid}/students",
        people.teacher,
        json={"student_ids": [people.s1.id, people.s2.id, people.s3.id]},
    )
    assert response.status_code == 200, response.text
    return cid


async def add_lesson(api: Api, user: User, cid: int, starts_at: datetime, **fields) -> dict:
    response = await api(
        "POST",
        f"/classes/{cid}/lessons",
        user,
        json={"title": fields.pop("title", "Lesson"), "starts_at": iso(starts_at), **fields},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def mark(api: Api, user: User, cid: int, lesson_id: int, records: list[dict]) -> Response:
    return await api(
        "PUT", f"/classes/{cid}/lessons/{lesson_id}/attendance", user, json={"records": records}
    )


async def add_assignment(api: Api, user: User, cid: int, **fields) -> dict:
    payload = {"title": "Homework", "assignment_type": "offline", **fields}
    if isinstance(payload.get("due_date"), datetime):
        payload["due_date"] = iso(payload["due_date"])
    response = await api("POST", f"/classes/{cid}/assignments", user, json=payload)
    assert response.status_code == 201, response.text
    return response.json()


async def grade(api: Api, user: User, cid: int, aid: int, grades: list[dict]) -> Response:
    return await api(
        "PUT", f"/classes/{cid}/assignments/{aid}/grades", user, json={"grades": grades}
    )


def row_for(rows: list[dict], student: User) -> dict:
    return next(row for row in rows if row["student_id"] == student.id)


# ===== Access =====


@pytest.mark.asyncio
async def test_teachers_see_only_their_own_classes(api, people, class_id, session):
    response = await api("POST", "/classes", people.other, json={"name": "Oscar's class"})
    other_id = response.json()["id"]
    lesson = await add_lesson(api, people.other, other_id, ago(hours=1))
    assignment = await add_assignment(api, people.other, other_id)
    await api(
        "POST", f"/classes/{other_id}/students", people.other, json={"student_ids": [people.s1.id]}
    )
    evaluation = await api(
        "POST",
        f"/classes/{other_id}/evaluations",
        people.other,
        json={"student_id": people.s1.id, "period_label": "Week 1"},
    )
    assert evaluation.status_code == 201

    mine = await api("GET", "/classes", people.teacher)
    assert [c["id"] for c in mine.json()] == [class_id]
    assert mine.json()[0]["teacher"] == {"id": people.teacher.id, "full_name": "Tina Teacher"}
    assert mine.json()[0]["student_count"] == 3
    theirs = await api("GET", "/classes", people.other)
    assert [c["id"] for c in theirs.json()] == [other_id]
    everything = await api("GET", "/classes", people.admin)
    assert {c["id"] for c in everything.json()} == {class_id, other_id}

    eid = evaluation.json()["id"]
    hidden = [
        ("GET", f"/classes/{other_id}", None),
        ("PATCH", f"/classes/{other_id}", {"name": "Mine now"}),
        ("DELETE", f"/classes/{other_id}", None),
        ("GET", f"/classes/{other_id}/lessons", None),
        ("GET", f"/classes/{other_id}/lessons/{lesson['id']}/attendance", None),
        ("PUT", f"/classes/{other_id}/lessons/{lesson['id']}/attendance", {"records": []}),
        ("GET", f"/classes/{other_id}/assignments/{assignment['id']}/submissions", None),
        ("PUT", f"/classes/{other_id}/assignments/{assignment['id']}/grades", {"grades": []}),
        ("GET", f"/classes/{other_id}/gradebook", None),
        ("GET", f"/classes/{other_id}/overview", None),
        ("GET", f"/classes/{other_id}/evaluations", None),
        ("PATCH", f"/classes/{other_id}/evaluations/{eid}", {"strengths": "x"}),
        ("DELETE", f"/classes/{other_id}/evaluations/{eid}", None),
        ("POST", f"/classes/{other_id}/sync", None),
        # Another class's lesson, assignment or evaluation through my own class
        ("GET", f"/classes/{class_id}/lessons/{lesson['id']}/attendance", None),
        ("PATCH", f"/classes/{class_id}/lessons/{lesson['id']}", {"title": "x"}),
        ("GET", f"/classes/{class_id}/assignments/{assignment['id']}/submissions", None),
        ("DELETE", f"/classes/{class_id}/assignments/{assignment['id']}", None),
        ("PATCH", f"/classes/{class_id}/evaluations/{eid}", {"strengths": "x"}),
    ]
    for method, url, body in hidden:
        response = await api(method, url, people.teacher, json=body)
        assert response.status_code == 404, (method, url, response.text)

    # The admin can open it
    assert (await api("GET", f"/classes/{other_id}", people.admin)).status_code == 200


@pytest.mark.asyncio
async def test_students_and_marketing_cannot_use_class_management(api, people, class_id):
    for user in (people.s1, people.marketer):
        assert (await api("GET", "/classes", user)).status_code == 403
        assert (await api("GET", f"/classes/{class_id}", user)).status_code == 403
        response = await api("POST", "/classes", user, json={"name": "Nope"})
        assert response.status_code == 403

    # Only admins list the teachers a class can be given to
    assert (await api("GET", "/classes/teachers", people.teacher)).status_code == 403
    response = await api("GET", "/classes/teachers", people.admin)
    assert response.status_code == 200
    assert {t["id"] for t in response.json()} == {
        people.teacher.id,
        people.other.id,
        people.admin.id,
    }
    assert set(response.json()[0]) == {"id", "full_name", "email"}


@pytest.mark.asyncio
async def test_create_and_update_class(api, people, session):
    # A teacher always owns what they create
    response = await api(
        "POST",
        "/classes",
        people.teacher,
        json={
            "name": "  Evening  ",
            "teacher_id": people.other.id,
            "grading_weights": {"quiz": 40},
        },
    )
    assert response.status_code == 201
    data = response.json()
    assert data["name"] == "Evening"
    assert data["teacher"]["id"] == people.teacher.id
    assert data["grading_weights"]["quiz"] == 40
    assert data["grading_weights"]["homework"] == 30
    assert data["students"] == []
    cid = data["id"]

    # An admin may give a class to a teacher, but not to a student
    response = await api("POST", "/classes", people.admin, json={"name": "Admin's"})
    assert response.json()["teacher"]["id"] == people.admin.id
    response = await api(
        "POST", "/classes", people.admin, json={"name": "Given", "teacher_id": people.other.id}
    )
    assert response.json()["teacher"]["id"] == people.other.id
    response = await api(
        "POST", "/classes", people.admin, json={"name": "Bad", "teacher_id": people.s1.id}
    )
    assert response.status_code == 422
    # One default organization holds every class
    assert await session.scalar(select(func.count()).select_from(Organization)) == 1

    response = await api(
        "PATCH", f"/classes/{cid}", people.teacher, json={"teacher_id": people.other.id}
    )
    assert response.status_code == 403
    response = await api(
        "PATCH",
        f"/classes/{cid}",
        people.teacher,
        json={"schedule": "Mon/Wed 16:00", "grading_weights": None},
    )
    assert response.status_code == 200
    assert response.json()["schedule"] == "Mon/Wed 16:00"
    assert response.json()["grading_weights"]["quiz"] == 20
    assert (
        await api("PATCH", f"/classes/{cid}", people.teacher, json={"name": None})
    ).status_code == 422

    response = await api(
        "PATCH", f"/classes/{cid}", people.admin, json={"teacher_id": people.other.id}
    )
    assert response.json()["teacher"]["id"] == people.other.id
    assert (await api("GET", f"/classes/{cid}", people.teacher)).status_code == 404

    # Archived classes are hidden unless asked for
    await api("PATCH", f"/classes/{cid}", people.other, json={"is_active": False})
    listed = await api("GET", "/classes", people.other)
    assert cid not in [c["id"] for c in listed.json()]
    listed = await api("GET", "/classes?include_inactive=true", people.other)
    assert cid in [c["id"] for c in listed.json()]


@pytest.mark.asyncio
async def test_roster(api, people, class_id, session):
    detail = (await api("GET", f"/classes/{class_id}", people.teacher)).json()
    assert [s["full_name"] for s in detail["students"]] == [
        "Alice Student",
        "Bob Student",
        "Cara Student",
    ]
    assert set(detail["students"][0]) == {"id", "full_name", "email", "enrolled_at"}

    # Only accounts with the student role can join
    for bad in (people.teacher.id, 99999):
        response = await api(
            "POST", f"/classes/{class_id}/students", people.teacher, json={"student_ids": [bad]}
        )
        assert response.status_code == 422

    response = await api("GET", f"/classes/{class_id}/student-search?q=st", people.teacher)
    assert [s["id"] for s in response.json()] == [people.outsider.id]
    response = await api("GET", f"/classes/{class_id}/student-search?q=s", people.teacher)
    assert response.status_code == 422

    response = await api("DELETE", f"/classes/{class_id}/students/{people.s3.id}", people.teacher)
    assert response.status_code == 204
    response = await api("DELETE", f"/classes/{class_id}/students/{people.s3.id}", people.teacher)
    assert response.status_code == 404
    detail = (await api("GET", f"/classes/{class_id}", people.teacher)).json()
    assert people.s3.id not in [s["id"] for s in detail["students"]]
    response = await api("GET", f"/classes/{class_id}/student-search?q=cara", people.teacher)
    assert [s["id"] for s in response.json()] == [people.s3.id]

    # Adding them back re-activates the old enrolment
    response = await api(
        "POST",
        f"/classes/{class_id}/students",
        people.teacher,
        json={"student_ids": [people.s3.id]},
    )
    assert people.s3.id in [s["id"] for s in response.json()["students"]]


@pytest.mark.asyncio
async def test_student_ids_must_be_active_members(api, people, class_id):
    lesson = await add_lesson(api, people.teacher, class_id, ago(hours=1))
    assignment = await add_assignment(api, people.teacher, class_id)
    await api("DELETE", f"/classes/{class_id}/students/{people.s3.id}", people.teacher)

    for student in (people.outsider, people.s3):
        response = await mark(
            api,
            people.teacher,
            class_id,
            lesson["id"],
            [{"student_id": student.id, "status": "present"}],
        )
        assert response.status_code == 422
        response = await grade(
            api,
            people.teacher,
            class_id,
            assignment["id"],
            [{"student_id": student.id, "grade": 5}],
        )
        assert response.status_code == 422
        response = await api(
            "POST",
            f"/classes/{class_id}/evaluations",
            people.teacher,
            json={"student_id": student.id, "period_label": "Week 1"},
        )
        assert response.status_code == 422


# ===== Lessons and attendance =====


@pytest.mark.asyncio
async def test_attendance_upsert_is_idempotent_and_completes_the_lesson(
    api, people, class_id, session
):
    lesson = await add_lesson(api, people.teacher, class_id, ago(hours=1), topic="Algebra")
    assert lesson["status"] == "scheduled"
    assert lesson["attendance"]["unmarked"] == 3

    records = [
        {"student_id": people.s1.id, "status": "present"},
        {"student_id": people.s2.id, "status": "absent", "note": "Sick"},
    ]
    first = await mark(api, people.teacher, class_id, lesson["id"], records)
    assert first.status_code == 200
    second = await mark(api, people.teacher, class_id, lesson["id"], records)
    assert second.json() == first.json()
    assert row_for(second.json(), people.s2) == {
        "student_id": people.s2.id,
        "full_name": "Bob Student",
        "status": "absent",
        "note": "Sick",
    }
    assert row_for(second.json(), people.s3)["status"] is None
    count = await session.scalar(
        select(func.count()).where(LessonAttendance.lesson_id == lesson["id"])
    )
    assert count == 2

    lessons = (await api("GET", f"/classes/{class_id}/lessons", people.teacher)).json()
    assert lessons[0]["status"] == "completed"
    assert lessons[0]["attendance"] == {
        "present": 1,
        "absent": 1,
        "late": 0,
        "excused": 0,
        "unmarked": 1,
    }

    # Change one mark and clear another; a missing note keeps the old one
    response = await mark(
        api,
        people.teacher,
        class_id,
        lesson["id"],
        [
            {"student_id": people.s2.id, "status": "late"},
            {"student_id": people.s1.id, "status": None},
        ],
    )
    assert row_for(response.json(), people.s2)["status"] == "late"
    assert row_for(response.json(), people.s2)["note"] == "Sick"
    assert row_for(response.json(), people.s1)["status"] is None

    # Each student once per request
    response = await mark(
        api,
        people.teacher,
        class_id,
        lesson["id"],
        [
            {"student_id": people.s1.id, "status": "present"},
            {"student_id": people.s1.id, "status": "absent"},
        ],
    )
    assert response.status_code == 422

    # A lesson that hasn't started stays scheduled
    future = await add_lesson(api, people.teacher, class_id, ahead(days=1))
    await mark(
        api,
        people.teacher,
        class_id,
        future["id"],
        [{"student_id": people.s1.id, "status": "excused"}],
    )
    lessons = (await api("GET", f"/classes/{class_id}/lessons", people.teacher)).json()
    assert [lesson["status"] for lesson in lessons] == ["completed", "scheduled"]

    # Lesson validation
    response = await api(
        "POST",
        f"/classes/{class_id}/lessons",
        people.teacher,
        json={
            "title": "x",
            "starts_at": iso(ahead(days=2)),
            "materials_url": "javascript:alert(1)",
        },
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_attendance_rate_excludes_excused(api, people, class_id):
    for status in ("present", "absent", "excused", "late"):
        lesson = await add_lesson(api, people.teacher, class_id, ago(days=1))
        await mark(
            api,
            people.teacher,
            class_id,
            lesson["id"],
            [{"student_id": people.s1.id, "status": status}],
        )
    # Marks on a lesson that hasn't happened don't count
    future = await add_lesson(api, people.teacher, class_id, ahead(days=1))
    await mark(
        api,
        people.teacher,
        class_id,
        future["id"],
        [{"student_id": people.s1.id, "status": "absent"}],
    )

    book = (await api("GET", f"/classes/{class_id}/gradebook", people.teacher)).json()
    assert row_for(book["students"], people.s1)["attendance_rate"] == 0.667
    assert row_for(book["students"], people.s2)["attendance_rate"] is None


@pytest.mark.asyncio
async def test_delete_lesson_and_class(api, people, class_id, session):
    lesson = await add_lesson(api, people.teacher, class_id, ago(hours=2))
    await mark(
        api,
        people.teacher,
        class_id,
        lesson["id"],
        [{"student_id": people.s1.id, "status": "present"}],
    )
    assignment = await add_assignment(api, people.teacher, class_id, lesson_id=lesson["id"])

    response = await api("DELETE", f"/classes/{class_id}/lessons/{lesson['id']}", people.teacher)
    assert response.status_code == 204
    assert await session.scalar(select(func.count()).select_from(LessonAttendance)) == 0
    listed = (await api("GET", f"/classes/{class_id}/assignments", people.teacher)).json()
    assert listed[0]["id"] == assignment["id"]
    assert listed[0]["lesson_id"] is None

    await grade(
        api, people.teacher, class_id, assignment["id"], [{"student_id": people.s1.id, "grade": 90}]
    )
    await api(
        "POST",
        f"/classes/{class_id}/evaluations",
        people.teacher,
        json={"student_id": people.s1.id, "period_label": "Week 1"},
    )
    response = await api("DELETE", f"/classes/{class_id}", people.teacher)
    assert response.status_code == 204
    assert (await api("GET", f"/classes/{class_id}", people.teacher)).status_code == 404
    for model in (Class, Assignment, AssignmentSubmission, StudentEvaluation, ClassLesson):
        assert await session.scalar(select(func.count()).select_from(model)) == 0
    # The organization stays for the next class
    assert await session.scalar(select(func.count()).select_from(Organization)) == 1


# ===== Assignments and automatic grading =====


@pytest_asyncio.fixture
async def sat_test(session: AsyncSession) -> Test:
    test = Test(title="Practice Test 3", test_type=TestType.FULL_TEST, is_published=True)
    session.add(test)
    await session.commit()
    return test


async def add_test_attempt(
    session: AsyncSession,
    user: User,
    test: Test,
    score: int | None,
    started: datetime,
    completed: datetime | None = None,
) -> TestAttempt:
    attempt = TestAttempt(
        user_id=user.id,
        test_id=test.id,
        status=AttemptStatus.COMPLETED if score else AttemptStatus.IN_PROGRESS,
        started_at=started,
        completed_at=(completed or started + timedelta(hours=2)) if score else None,
        total_score=score,
    )
    session.add(attempt)
    await session.commit()
    return attempt


async def backdate(session: AsyncSession, assignment_id: int, created_at: datetime) -> None:
    assignment = await session.get(Assignment, assignment_id)
    assignment.created_at = created_at
    await session.commit()


@pytest.mark.asyncio
async def test_test_assignment_is_graded_from_attempts(api, people, class_id, session, sat_test):
    due = ago(hours=8)
    full = await add_assignment(
        api,
        people.teacher,
        class_id,
        title="Mock",
        category="mock_test",
        assignment_type="test",
        test_id=sat_test.id,
        due_date=due,
    )
    assert full["max_score"] == 1600
    assert full["test_title"] == "Practice Test 3"
    scaled = await add_assignment(
        api,
        people.teacher,
        class_id,
        title="Mock (out of 100)",
        assignment_type="test",
        test_id=sat_test.id,
        max_score=100,
    )
    for assignment in (full, scaled):
        await backdate(session, assignment["id"], ago(days=1))

    # Before the assignment was set: ignored, however good
    await add_test_attempt(session, people.s1, sat_test, 1580, started=ago(days=2))
    await add_test_attempt(session, people.s1, sat_test, 1200, started=ago(hours=20))
    best = await add_test_attempt(
        session, people.s1, sat_test, 1350, started=ago(hours=9), completed=ago(hours=7)
    )
    await add_test_attempt(session, people.s1, sat_test, None, started=ago(hours=1))

    rows = (
        await api(
            "GET", f"/classes/{class_id}/assignments/{full['id']}/submissions", people.teacher
        )
    ).json()
    alice = row_for(rows, people.s1)
    assert alice["status"] == "graded"
    assert alice["grade"] == 1350
    assert alice["test_attempt_id"] == best.id
    assert alice["is_late"] is True  # finished after the due date
    assert row_for(rows, people.s2)["status"] == "missing"

    rows = (
        await api(
            "GET", f"/classes/{class_id}/assignments/{scaled['id']}/submissions", people.teacher
        )
    ).json()
    assert row_for(rows, people.s1)["grade"] == 84.4  # 1350 / 1600 * 100
    assert row_for(rows, people.s1)["is_late"] is False  # no due date
    assert row_for(rows, people.s2)["status"] == "pending"

    # Nothing left to do on a second pass
    assert (await api("POST", f"/classes/{class_id}/sync", people.teacher)).json() == {"updated": 0}

    # A teacher's own mark is never overwritten by a better attempt
    response = await grade(
        api,
        people.teacher,
        class_id,
        full["id"],
        [{"student_id": people.s1.id, "grade": 1000, "feedback": "Redo"}],
    )
    assert row_for(response.json(), people.s1)["grade"] == 1000
    await add_test_attempt(
        session, people.s1, sat_test, 1500, started=ago(minutes=30), completed=ago(minutes=5)
    )
    await api("POST", f"/classes/{class_id}/sync", people.teacher)
    rows = (
        await api(
            "GET", f"/classes/{class_id}/assignments/{full['id']}/submissions", people.teacher
        )
    ).json()
    assert row_for(rows, people.s1)["grade"] == 1000
    assert row_for(rows, people.s1)["feedback"] == "Redo"

    # Removing the teacher's mark hands it back to automatic grading, feedback kept
    await grade(
        api, people.teacher, class_id, full["id"], [{"student_id": people.s1.id, "grade": None}]
    )
    rows = (
        await api(
            "GET", f"/classes/{class_id}/assignments/{full['id']}/submissions", people.teacher
        )
    ).json()
    assert row_for(rows, people.s1)["grade"] == 1500
    assert row_for(rows, people.s1)["feedback"] == "Redo"

    # Grades must fit the scale
    response = await grade(
        api, people.teacher, class_id, scaled["id"], [{"student_id": people.s2.id, "grade": 101}]
    )
    assert response.status_code == 422

    listed = (await api("GET", f"/classes/{class_id}/assignments", people.teacher)).json()
    stats = next(a for a in listed if a["id"] == full["id"])["stats"]
    assert stats == {"submitted": 0, "graded": 1, "missing": 2, "pending": 0, "average_pct": 93.8}


@pytest.mark.asyncio
async def test_course_homework_is_graded_from_homework_attempts(api, people, class_id, session):
    course = Course(title="SAT Math")
    session.add(course)
    await session.flush()
    topic = CourseTopic(course_id=course.id, title="Linear equations")
    session.add(topic)
    await session.flush()
    session.add_all(
        [
            HomeworkAttempt(
                user_id=people.s1.id,
                topic_id=topic.id,
                completed_at=ago(hours=3),
                score_correct=6,
                score_total=10,
            ),
            HomeworkAttempt(
                user_id=people.s1.id,
                topic_id=topic.id,
                completed_at=ago(hours=2),
                score_correct=8,
                score_total=10,
            ),
            # Not finished: doesn't count
            HomeworkAttempt(
                user_id=people.s1.id, topic_id=topic.id, score_correct=10, score_total=10
            ),
        ]
    )
    await session.commit()

    assignment = await add_assignment(
        api,
        people.teacher,
        class_id,
        assignment_type="course_homework",
        course_topic_id=topic.id,
        max_score=50,
    )
    assert assignment["course_topic_title"] == "Linear equations"
    assert assignment["stats"]["graded"] == 1
    rows = (
        await api(
            "GET", f"/classes/{class_id}/assignments/{assignment['id']}/submissions", people.teacher
        )
    ).json()
    assert row_for(rows, people.s1)["grade"] == 40.0
    assert row_for(rows, people.s2)["status"] == "pending"

    # The student sees where to do it
    mine = (await api("GET", f"/my/classes/{class_id}", people.s1)).json()
    assert mine["assignments"][0]["course_id"] == course.id
    assert mine["assignments"][0]["my_submission"]["grade"] == 40.0


@pytest.mark.asyncio
async def test_assignment_validation(api, people, class_id):
    response = await api("POST", "/classes", people.other, json={"name": "Other"})
    other_lesson = await add_lesson(api, people.other, response.json()["id"], ahead(days=1))

    bad_payloads = [
        {"assignment_type": "test"},
        {"assignment_type": "test", "test_id": 999},
        {"assignment_type": "course_homework", "course_topic_id": 999},
        {"assignment_type": "offline", "lesson_id": other_lesson["id"]},
        {"assignment_type": "offline", "max_score": 0},
        {"assignment_type": "offline", "category": "vibes"},
        {"assignment_type": "essay"},
    ]
    for payload in bad_payloads:
        response = await api(
            "POST",
            f"/classes/{class_id}/assignments",
            people.teacher,
            json={"title": "x", **payload},
        )
        assert response.status_code == 422, payload


# ===== Gradebook and overview =====


@pytest.mark.asyncio
async def test_gradebook_arithmetic(api, people, class_id):
    h1 = await add_assignment(
        api, people.teacher, class_id, title="H1", max_score=10, due_date=ago(days=1)
    )
    h2 = await add_assignment(
        api, people.teacher, class_id, title="H2", max_score=20, due_date=ahead(days=1)
    )
    q1 = await add_assignment(api, people.teacher, class_id, title="Q1", category="quiz")
    draft = await add_assignment(api, people.teacher, class_id, title="Draft", is_published=False)

    await grade(api, people.teacher, class_id, h1["id"], [{"student_id": people.s1.id, "grade": 8}])
    await grade(
        api, people.teacher, class_id, h2["id"], [{"student_id": people.s1.id, "grade": 10}]
    )
    await grade(
        api,
        people.teacher,
        class_id,
        q1["id"],
        [{"student_id": people.s1.id, "grade": 90}, {"student_id": people.s2.id, "grade": 60}],
    )
    await grade(
        api, people.teacher, class_id, draft["id"], [{"student_id": people.s1.id, "grade": 0}]
    )

    book = (await api("GET", f"/classes/{class_id}/gradebook", people.teacher)).json()
    assert book["weights"]["homework"] == 30
    assert [a["title"] for a in book["assignments"]] == ["H1", "H2", "Q1"]  # drafts left out

    alice = row_for(book["students"], people.s1)
    assert alice["category_averages"] == {"homework": 65.0, "quiz": 90.0}
    assert alice["overall"] == 75.0  # (65 * 30 + 90 * 20) / 50
    assert alice["missing_count"] == 0
    assert alice["cells"][str(h1["id"])] == {"grade": 8.0, "status": "graded", "is_late": False}

    bob = row_for(book["students"], people.s2)
    assert bob["cells"][str(h1["id"])]["status"] == "missing"  # counts as 0
    assert bob["cells"][str(h2["id"])]["status"] == "pending"  # not due yet: not counted
    assert bob["category_averages"] == {"homework": 0.0, "quiz": 60.0}
    assert bob["overall"] == 24.0
    assert bob["missing_count"] == 1

    cara = row_for(book["students"], people.s3)
    assert cara["category_averages"] == {"homework": 0.0}
    assert cara["overall"] == 0.0

    # A category weighted 0 drops out; the rest are rescaled
    await api(
        "PATCH", f"/classes/{class_id}", people.teacher, json={"grading_weights": {"quiz": 0}}
    )
    book = (await api("GET", f"/classes/{class_id}/gradebook", people.teacher)).json()
    assert row_for(book["students"], people.s1)["overall"] == 65.0


@pytest.mark.asyncio
async def test_overview_and_at_risk(api, people, class_id):
    lessons = [await add_lesson(api, people.teacher, class_id, ago(days=d)) for d in (3, 2, 1)]
    for index, lesson in enumerate(lessons):
        await mark(
            api,
            people.teacher,
            class_id,
            lesson["id"],
            [
                {"student_id": people.s1.id, "status": "present"},
                {"student_id": people.s2.id, "status": "present"},
                {"student_id": people.s3.id, "status": "present" if index == 0 else "absent"},
            ],
        )
    await add_lesson(api, people.teacher, class_id, ahead(days=2), title="Later")
    await add_lesson(api, people.teacher, class_id, ahead(days=1), title="Next")
    await add_lesson(api, people.teacher, class_id, ahead(days=1), status="cancelled")

    for title in ("H1", "H2"):
        assignment = await add_assignment(
            api, people.teacher, class_id, title=title, due_date=ago(hours=1)
        )
        await grade(
            api,
            people.teacher,
            class_id,
            assignment["id"],
            [{"student_id": people.s1.id, "grade": 90}, {"student_id": people.s3.id, "grade": 90}],
        )

    data = (await api("GET", f"/classes/{class_id}/overview", people.teacher)).json()
    assert data["student_count"] == 3
    assert data["lessons_completed"] == 3
    assert data["lessons_upcoming"] == 2
    assert data["attendance_rate"] == 0.778  # 7 of 9
    assert data["average_overall"] == 60.0  # (90 + 0 + 90) / 3
    assert data["homework_completion_rate"] == 0.667  # 4 done, 2 missing
    assert [lesson["title"] for lesson in data["upcoming_lessons"]] == ["Next", "Later"]
    at_risk = {row["student_id"]: row["reasons"] for row in data["at_risk"]}
    assert at_risk == {
        people.s2.id: ["Low average (0%)", "2 missing assignments"],
        people.s3.id: ["Low attendance (33%)"],
    }

    summary = next(c for c in (await api("GET", "/classes", people.teacher)).json())
    assert summary["next_lesson_at"] is not None


# ===== Evaluations =====


@pytest.mark.asyncio
async def test_evaluations(api, people, class_id):
    url = f"/classes/{class_id}/evaluations"
    payload = {
        "student_id": people.s1.id,
        "period_label": "September 2026",
        "math_rating": 4,
        "predicted_score": 1400,
        "strengths": "Quick at algebra",
    }
    response = await api("POST", url, people.teacher, json=payload)
    assert response.status_code == 201
    first = response.json()
    assert first["student_name"] == "Alice Student"
    assert first["teacher_name"] == "Tina Teacher"
    assert first["visible_to_student"] is False
    assert first["shared_with_parents_at"] is None

    assert (await api("POST", url, people.teacher, json=payload)).status_code == 409
    for bad in ({"math_rating": 6}, {"predicted_score": 1405}, {"period_label": " "}):
        assert (await api("POST", url, people.teacher, json={**payload, **bad})).status_code == 422

    second = await api(
        "POST",
        url,
        people.teacher,
        json={"student_id": people.s1.id, "period_label": "October 2026"},
    )
    assert second.status_code == 201
    response = await api(
        "PATCH",
        f"{url}/{second.json()['id']}",
        people.teacher,
        json={"period_label": "September 2026"},
    )
    assert response.status_code == 409
    response = await api(
        "PATCH", f"{url}/{second.json()['id']}", people.teacher, json={"visible_to_student": True}
    )
    assert response.json()["visible_to_student"] is True

    await api(
        "POST",
        url,
        people.teacher,
        json={"student_id": people.s2.id, "period_label": "September 2026"},
    )
    assert len((await api("GET", url, people.teacher)).json()) == 3
    assert len((await api("GET", f"{url}?student_id={people.s1.id}", people.teacher)).json()) == 2

    assert (await api("DELETE", f"{url}/{first['id']}", people.teacher)).status_code == 204
    assert len((await api("GET", f"{url}?student_id={people.s1.id}", people.teacher)).json()) == 1


# ===== The student's own view =====


@pytest.mark.asyncio
async def test_student_sees_only_their_own_data(api, people, class_id):
    await add_lesson(api, people.teacher, class_id, ahead(days=1), title="Next lesson")
    past = await add_lesson(api, people.teacher, class_id, ago(days=1), title="Past lesson")
    await mark(
        api,
        people.teacher,
        class_id,
        past["id"],
        [
            {"student_id": people.s1.id, "status": "late"},
            {"student_id": people.s2.id, "status": "absent"},
        ],
    )
    shown = await add_assignment(
        api,
        people.teacher,
        class_id,
        title="Essay",
        assignment_type="manual",
        due_date=ahead(days=2),
    )
    await add_assignment(api, people.teacher, class_id, title="Secret draft", is_published=False)
    await grade(
        api,
        people.teacher,
        class_id,
        shown["id"],
        [
            {"student_id": people.s1.id, "grade": 70, "feedback": "Good start"},
            {"student_id": people.s2.id, "grade": 20, "feedback": "Bob-only feedback"},
        ],
    )
    url = f"/classes/{class_id}/evaluations"
    await api(
        "POST",
        url,
        people.teacher,
        json={"student_id": people.s1.id, "period_label": "Visible", "visible_to_student": True},
    )
    await api(
        "POST", url, people.teacher, json={"student_id": people.s1.id, "period_label": "Hidden"}
    )
    await api(
        "POST",
        url,
        people.teacher,
        json={"student_id": people.s2.id, "period_label": "Bob's", "visible_to_student": True},
    )

    listed = (await api("GET", "/my/classes", people.s1)).json()
    assert len(listed) == 1
    assert listed[0]["teacher_name"] == "Tina Teacher"
    assert listed[0]["next_lesson"]["title"] == "Next lesson"
    assert listed[0]["pending_assignments"] == 0
    assert listed[0]["attendance_rate"] == 1.0

    response = await api("GET", f"/my/classes/{class_id}", people.s1)
    assert response.status_code == 200
    data = response.json()
    assert "shared_with_parents" not in response.text
    for other in ("Bob", "Cara", "Secret draft"):
        assert other not in response.text
    assert [a["title"] for a in data["assignments"]] == ["Essay"]
    assert data["assignments"][0]["my_submission"]["grade"] == 70
    assert data["assignments"][0]["my_submission"]["feedback"] == "Good start"
    assert [e["period_label"] for e in data["evaluations"]] == ["Visible"]
    lessons = {lesson["title"]: lesson for lesson in data["lessons"]}
    assert lessons["Past lesson"]["my_attendance"] == "late"
    assert lessons["Next lesson"]["my_attendance"] is None
    assert data["summary"] == {
        "category_averages": {"homework": 70.0},
        "overall": 70.0,
        "attendance_rate": 1.0,
        "missing_count": 0,
    }

    # Not a member (or not any more): 404
    assert (await api("GET", f"/my/classes/{class_id}", people.outsider)).status_code == 404
    assert (await api("GET", "/my/classes", people.outsider)).json() == []
    await api("DELETE", f"/classes/{class_id}/students/{people.s3.id}", people.teacher)
    assert (await api("GET", f"/my/classes/{class_id}", people.s3)).status_code == 404


@pytest.mark.asyncio
async def test_submit_rules(api, people, class_id):
    manual = await add_assignment(
        api, people.teacher, class_id, assignment_type="manual", due_date=ahead(days=1)
    )
    submit = f"/my/classes/{class_id}/assignments/{manual['id']}/submit"

    response = await api("POST", submit, people.s1, json={"content": "My essay"})
    assert response.status_code == 200
    assert response.json()["status"] == "submitted"
    assert response.json()["is_late"] is False
    response = await api(
        "POST", submit, people.s1, json={"attachment_url": "https://docs.example.com/essay"}
    )
    assert response.json()["content"] is None
    assert response.json()["attachment_url"] == "https://docs.example.com/essay"

    for bad in (
        {},
        {"content": "   "},
        {"attachment_url": "javascript:alert(1)"},
        {"content": "x" * 10001},
    ):
        assert (await api("POST", submit, people.s1, json=bad)).status_code == 422

    rows = (
        await api(
            "GET", f"/classes/{class_id}/assignments/{manual['id']}/submissions", people.teacher
        )
    ).json()
    assert row_for(rows, people.s1)["attachment_url"] == "https://docs.example.com/essay"
    assert row_for(rows, people.s1)["status"] == "submitted"

    # Graded: no more changes
    await grade(
        api, people.teacher, class_id, manual["id"], [{"student_id": people.s1.id, "grade": 95}]
    )
    assert (await api("POST", submit, people.s1, json={"content": "v3"})).status_code == 409

    # Past the deadline: refused unless late work is allowed, and then marked late
    closed = await add_assignment(
        api,
        people.teacher,
        class_id,
        assignment_type="manual",
        due_date=ago(hours=1),
        allow_late_submission=False,
    )
    response = await api(
        "POST",
        f"/my/classes/{class_id}/assignments/{closed['id']}/submit",
        people.s1,
        json={"content": "late"},
    )
    assert response.status_code == 403
    late = await add_assignment(
        api, people.teacher, class_id, assignment_type="manual", due_date=ago(hours=1)
    )
    response = await api(
        "POST",
        f"/my/classes/{class_id}/assignments/{late['id']}/submit",
        people.s1,
        json={"content": "late"},
    )
    assert response.status_code == 200
    assert response.json()["is_late"] is True

    # Only manual, published assignments of the student's own class
    offline = await add_assignment(api, people.teacher, class_id)
    response = await api(
        "POST",
        f"/my/classes/{class_id}/assignments/{offline['id']}/submit",
        people.s1,
        json={"content": "x"},
    )
    assert response.status_code == 400
    draft = await add_assignment(
        api, people.teacher, class_id, assignment_type="manual", is_published=False
    )
    response = await api(
        "POST",
        f"/my/classes/{class_id}/assignments/{draft['id']}/submit",
        people.s1,
        json={"content": "x"},
    )
    assert response.status_code == 404
    response = await api("POST", submit, people.outsider, json={"content": "x"})
    assert response.status_code == 404


# ===== Marketing =====


@pytest.mark.asyncio
async def test_marketing_sees_classes_and_evaluations_and_marks_them_shared(api, people, class_id):
    lesson = await add_lesson(api, people.teacher, class_id, ago(days=1))
    await mark(
        api,
        people.teacher,
        class_id,
        lesson["id"],
        [{"student_id": people.s1.id, "status": "present"}],
    )
    assignment = await add_assignment(api, people.teacher, class_id, max_score=10)
    await grade(
        api, people.teacher, class_id, assignment["id"], [{"student_id": people.s1.id, "grade": 9}]
    )
    url = f"/classes/{class_id}/evaluations"
    hidden = (
        await api(
            "POST", url, people.teacher, json={"student_id": people.s1.id, "period_label": "Week 1"}
        )
    ).json()
    bobs = (
        await api(
            "POST", url, people.teacher, json={"student_id": people.s2.id, "period_label": "Week 1"}
        )
    ).json()

    response = await api("GET", f"/marketing/students/{people.s1.id}", people.marketer)
    assert response.status_code == 200
    data = response.json()
    assert data["classes"] == [
        {
            "class_id": class_id,
            "class_name": "SAT Morning",
            "teacher_name": "Tina Teacher",
            "attendance_rate": 1.0,
            "overall": 90.0,
        }
    ]
    assert [e["id"] for e in data["evaluations"]] == [hidden["id"]]  # hidden ones too
    assert data["evaluations"][0]["class_name"] == "SAT Morning"

    share = f"/marketing/students/{people.s1.id}/evaluations/{hidden['id']}/share"
    assert (await api("POST", share, people.teacher)).status_code == 403
    response = await api("POST", share, people.marketer)
    assert response.status_code == 200
    assert response.json()["shared_with_parents_at"] is not None
    assert response.json()["shared_with_parents_by_id"] == people.marketer.id

    # Someone else's evaluation through this student's page
    response = await api(
        "POST",
        f"/marketing/students/{people.s1.id}/evaluations/{bobs['id']}/share",
        people.marketer,
    )
    assert response.status_code == 404

    # Teachers see that it went to the parents; the student doesn't
    listed = (await api("GET", f"{url}?student_id={people.s1.id}", people.teacher)).json()
    assert listed[0]["shared_with_parents_at"] is not None
    await api("PATCH", f"{url}/{hidden['id']}", people.teacher, json={"visible_to_student": True})
    response = await api("GET", f"/my/classes/{class_id}", people.s1)
    assert len(response.json()["evaluations"]) == 1
    assert "shared_with_parents" not in response.text


# ===== Organizations lock-down =====


@pytest.mark.asyncio
async def test_organizations_are_locked_down(api, people, session):
    payload = {"name": "My Own Center", "slug": "my-own-center"}
    for user in (people.s1, people.teacher, people.marketer):
        assert (await api("POST", "/organizations", user, json=payload)).status_code == 403
    assert (await api("POST", "/organizations", people.admin, json=payload)).status_code in (
        200,
        201,
    )

    # A teacher running an organization sees parents' names but not how to reach them
    org = Organization(name="Parents Center", slug="parents-center")
    session.add(org)
    await session.flush()
    session.add_all(
        [
            OrganizationMember(organization_id=org.id, user_id=people.teacher.id, role="owner"),
            OrganizationMember(
                organization_id=org.id,
                user_id=people.s1.id,
                role="student",
                parent_name="Parent Name",
                parent_email="parent@example.com",
                parent_phone=PHONES[4],
            ),
        ]
    )
    await session.commit()
    response = await api("GET", f"/organizations/{org.id}/members", people.teacher)
    assert response.status_code == 200
    assert PHONES[4] not in response.text
    assert "parent@example.com" not in response.text
    alice = next(m for m in response.json()["members"] if m["user_id"] == people.s1.id)
    assert alice["parent_name"] == "Parent Name"


# ===== Review fixes =====


async def submission_of(session: AsyncSession, assignment_id: int, student: User):
    return await session.scalar(
        select(AssignmentSubmission).where(
            AssignmentSubmission.assignment_id == assignment_id,
            AssignmentSubmission.student_id == student.id,
        )
    )


@pytest.mark.asyncio
async def test_only_full_tests_can_be_assigned(api, people, class_id, session):
    section = Test(title="Math Section", test_type=TestType.SECTION_TEST, is_published=True)
    session.add(section)
    await session.commit()
    response = await api(
        "POST",
        f"/classes/{class_id}/assignments",
        people.teacher,
        json={"title": "x", "assignment_type": "test", "test_id": section.id},
    )
    assert response.status_code == 422
    assert "full" in response.json()["detail"]


@pytest.mark.asyncio
async def test_attendance_taken_early_counts_once_the_lesson_starts(api, people, class_id, session):
    lesson = await add_lesson(api, people.teacher, class_id, ahead(hours=1))
    records = [{"student_id": people.s1.id, "status": "absent"}]
    assert (await mark(api, people.teacher, class_id, lesson["id"], records)).status_code == 200
    listed = (await api("GET", f"/classes/{class_id}/lessons", people.teacher)).json()
    assert listed[0]["status"] == "scheduled"

    row = await session.get(ClassLesson, lesson["id"])
    row.starts_at = ago(minutes=5)
    await session.commit()

    listed = (await api("GET", f"/classes/{class_id}/lessons", people.teacher)).json()
    assert listed[0]["status"] == "completed"
    book = (await api("GET", f"/classes/{class_id}/gradebook", people.teacher)).json()
    alice = next(s for s in book["students"] if s["student_id"] == people.s1.id)
    assert alice["attendance_rate"] == 0

    # A started lesson nobody was marked in stays as it is
    empty = await add_lesson(api, people.teacher, class_id, ago(hours=1), title="Empty")
    listed = (await api("GET", f"/classes/{class_id}/lessons", people.teacher)).json()
    assert next(item for item in listed if item["id"] == empty["id"])["status"] == "scheduled"


@pytest.mark.asyncio
async def test_feedback_on_an_automatic_mark_keeps_it_automatic(
    api, people, class_id, session, sat_test
):
    assignment = await add_assignment(
        api, people.teacher, class_id, assignment_type="test", test_id=sat_test.id
    )
    await backdate(session, assignment["id"], ago(days=1))
    await add_test_attempt(session, people.s1, sat_test, 1300, started=ago(hours=5))
    await api("POST", f"/classes/{class_id}/sync", people.teacher)

    # The grades sheet sends the unchanged grade along with the new feedback
    response = await grade(
        api,
        people.teacher,
        class_id,
        assignment["id"],
        [{"student_id": people.s1.id, "grade": 1300, "feedback": "Good pacing"}],
    )
    assert response.status_code == 200
    assert (await submission_of(session, assignment["id"], people.s1)).graded_by_id is None

    await add_test_attempt(session, people.s1, sat_test, 1450, started=ago(hours=2))
    await api("POST", f"/classes/{class_id}/sync", people.teacher)
    url = f"/classes/{class_id}/assignments/{assignment['id']}/submissions"
    alice = row_for((await api("GET", url, people.teacher)).json(), people.s1)
    assert alice["grade"] == 1450
    assert alice["feedback"] == "Good pacing"


@pytest.mark.asyncio
async def test_clearing_a_mark_after_relinking_the_test(api, people, class_id, session, sat_test):
    other_test = Test(title="Practice Test 4", test_type=TestType.FULL_TEST, is_published=True)
    session.add(other_test)
    await session.commit()
    assignment = await add_assignment(
        api, people.teacher, class_id, assignment_type="test", test_id=sat_test.id
    )
    await backdate(session, assignment["id"], ago(days=1))
    await add_test_attempt(session, people.s1, sat_test, 1400, started=ago(hours=5))
    await api("POST", f"/classes/{class_id}/sync", people.teacher)
    await grade(
        api,
        people.teacher,
        class_id,
        assignment["id"],
        [{"student_id": people.s1.id, "grade": 1500}],
    )
    response = await api(
        "PATCH",
        f"/classes/{class_id}/assignments/{assignment['id']}",
        people.teacher,
        json={"test_id": other_test.id},
    )
    assert response.status_code == 200

    # No attempt on the new test: the old attempt's mark must not come back
    response = await grade(
        api,
        people.teacher,
        class_id,
        assignment["id"],
        [{"student_id": people.s1.id, "grade": None}],
    )
    alice = row_for(response.json(), people.s1)
    assert alice["status"] == "pending"
    assert alice["grade"] is None
    assert alice["submitted_at"] is None
    assert alice["test_attempt_id"] is None


@pytest.mark.asyncio
async def test_moving_the_deadline_updates_late_flags(api, people, class_id):
    assignment = await add_assignment(
        api, people.teacher, class_id, assignment_type="manual", due_date=ahead(days=1)
    )
    url = f"/classes/{class_id}/assignments/{assignment['id']}"
    response = await api(
        "POST",
        f"/my/classes/{class_id}/assignments/{assignment['id']}/submit",
        people.s1,
        json={"content": "My essay"},
    )
    assert response.json()["is_late"] is False

    await api("PATCH", url, people.teacher, json={"due_date": iso(ago(days=1))})
    rows = (await api("GET", f"{url}/submissions", people.teacher)).json()
    assert row_for(rows, people.s1)["is_late"] is True

    await api("PATCH", url, people.teacher, json={"due_date": None})
    rows = (await api("GET", f"{url}/submissions", people.teacher)).json()
    assert row_for(rows, people.s1)["is_late"] is False


@pytest.mark.asyncio
async def test_archived_classes_leave_the_students_view(api, people, class_id):
    second = (await api("POST", "/classes", people.teacher, json={"name": "SAT Evening"})).json()
    await api(
        "POST",
        f"/classes/{second['id']}/students",
        people.teacher,
        json={"student_ids": [people.s1.id]},
    )
    await add_assignment(api, people.teacher, class_id, title="A", due_date=ahead(days=1))
    await add_assignment(api, people.teacher, second["id"], title="B", due_date=ahead(days=1))
    await add_assignment(api, people.teacher, second["id"], title="C", due_date=ahead(days=2))

    # Each class counts only its own work
    listed = (await api("GET", "/my/classes", people.s1)).json()
    assert {item["id"]: item["pending_assignments"] for item in listed} == {
        class_id: 1,
        second["id"]: 2,
    }

    response = await api(
        "PATCH", f"/classes/{second['id']}", people.teacher, json={"is_active": False}
    )
    assert response.status_code == 200
    listed = (await api("GET", "/my/classes", people.s1)).json()
    assert [item["id"] for item in listed] == [class_id]
    assert (await api("GET", f"/my/classes/{second['id']}", people.s1)).status_code == 404

    # Marketing keeps the history
    detail = (await api("GET", f"/marketing/students/{people.s1.id}", people.marketer)).json()
    assert {item["class_id"] for item in detail["classes"]} == {class_id, second["id"]}


@pytest.mark.asyncio
async def test_students_never_see_a_teachers_email(api, people, session):
    nameless = await make_user(session, "nameless.teacher@x.com", UserRole.TEACHER, full_name=None)
    await session.commit()
    cid = (await api("POST", "/classes", nameless, json={"name": "Weekend"})).json()["id"]
    await api("POST", f"/classes/{cid}/students", nameless, json={"student_ids": [people.s1.id]})
    response = await api(
        "POST",
        f"/classes/{cid}/evaluations",
        nameless,
        json={"student_id": people.s1.id, "period_label": "May", "visible_to_student": True},
    )
    assert response.status_code == 201

    response = await api("GET", f"/my/classes/{cid}", people.s1)
    assert "nameless.teacher@x.com" not in response.text
    assert response.json()["evaluations"][0]["teacher_name"] is None
    assert response.json()["evaluations"][0]["student_name"] == "Alice Student"
    assert "nameless.teacher@x.com" not in (await api("GET", "/my/classes", people.s1)).text


@pytest.mark.asyncio
async def test_links_accept_any_scheme_case(api, people, class_id):
    assignment = await add_assignment(api, people.teacher, class_id, assignment_type="manual")
    url = f"/my/classes/{class_id}/assignments/{assignment['id']}/submit"
    response = await api(
        "POST", url, people.s1, json={"attachment_url": "HTTPS://drive.google.com/file"}
    )
    assert response.status_code == 200, response.text
    for bad in ("ftp://files.example.com/x", "javascript:alert(1)"):
        response = await api("POST", url, people.s2, json={"attachment_url": bad})
        assert response.status_code == 422


@pytest.mark.asyncio
async def test_nan_in_a_body_is_a_validation_error(api, people, class_id):
    assignment = await add_assignment(api, people.teacher, class_id)
    # Python's json accepts a bare NaN; the error report must still serialise
    response = await api.client.put(
        f"/api/v1/classes/{class_id}/assignments/{assignment['id']}/grades",
        content=f'{{"grades": [{{"student_id": {people.s1.id}, "grade": NaN}}]}}',
        headers={**auth_headers(token_for(people.teacher)), "Content-Type": "application/json"},
    )
    assert response.status_code == 422
    assert response.json()["detail"]


@pytest.mark.asyncio
async def test_course_options_list_published_courses_without_enrollment(
    api, people, session, test_full_sat
):
    shown = Course(title="SAT Math", is_published=True, order_index=1)
    hidden = Course(title="Draft Course", is_published=False)
    session.add_all([shown, hidden])
    await session.flush()
    linear = CourseTopic(course_id=shown.id, title="Linear equations", order_index=1)
    session.add_all(
        [
            CourseTopic(course_id=shown.id, title="Functions", order_index=2),
            linear,
            CourseTopic(course_id=hidden.id, title="Secret"),
        ]
    )
    await session.flush()
    question_ids = (await session.scalars(select(Question.id).limit(2))).all()
    session.add_all(
        HomeworkPool(topic_id=linear.id, question_id=question_id) for question_id in question_ids
    )
    await session.commit()

    response = await api("GET", "/classes/course-options", people.teacher)
    assert response.json() == [{"id": shown.id, "title": "SAT Math"}]
    url = f"/classes/course-options/{shown.id}/topics"
    topics = (await api("GET", url, people.teacher)).json()
    # The dialog warns about a topic whose homework pool is empty
    assert [(topic["title"], topic["pool_count"]) for topic in topics] == [
        ("Linear equations", 2),
        ("Functions", 0),
    ]
    response = await api("GET", f"/classes/course-options/{hidden.id}/topics", people.teacher)
    assert response.status_code == 404
    assert (await api("GET", "/classes/course-options", people.s1)).status_code == 403
