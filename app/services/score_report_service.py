"""
Score-report certificates for completed full-length mock tests.

Percentiles compare a score with each student's FIRST eligible attempt on the same
test, so retakes can't pad the population, and stay hidden until enough students
have taken it for the numbers to mean something.
"""

from datetime import datetime

from sqlalchemy import Row, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import TestAttempt, User
from app.models.enums import AttemptStatus, UserRole
from app.schemas.test import CertificateVerification, ScoreReport
from app.services.certificate_ids import make_certificate_id

MIN_TAKERS_FOR_PERCENTILES = 10


def is_mock_sitting(domain_breakdown: dict | None) -> bool:
    """Whether the attempt was a full sitting of the test as a mock, at standard time.

    start_test records this in the domain_breakdown metadata. Practice runs from before the
    test became a mock, and scoped or extended-time runs, don't count.
    """
    config = domain_breakdown.get("_config") if isinstance(domain_breakdown, dict) else None
    return (
        isinstance(config, dict)
        and config.get("mock") is True
        and config.get("scope", "full") == "full"
        and config.get("time_multiplier", 1.0) == 1.0
    )


def is_score_report_eligible(attempt: TestAttempt) -> bool:
    """A completed mock sitting (see is_mock_sitting) that scored both sections.

    A scoped attempt (single_module / rw_only / math_only) is COMPLETED after one part
    of the exam, so status alone does not mean the mock was actually sat.
    """
    return (
        attempt.status == AttemptStatus.COMPLETED
        and attempt.test is not None
        and attempt.test.is_mock
        and is_mock_sitting(attempt.domain_breakdown)
        and attempt.reading_writing_scaled_score is not None
        and attempt.math_scaled_score is not None
    )


def _scores(total: int | None, rw: int, math: int) -> tuple[int, int, int]:
    # A full attempt always stores total = rw + math; fall back to that if it's missing
    return (total if total is not None else rw + math), rw, math


def percentile(score: int, population: list[int]) -> int:
    """Share of the population scoring at or below `score`, clamped to 1..99."""
    at_or_below = sum(1 for value in population if value <= score)
    return max(1, min(99, round(100 * at_or_below / len(population))))


async def first_attempt_scores(db: AsyncSession, test_id: int) -> list[tuple[int, int, int]]:
    """(total, rw, math) of each student's first eligible attempt on this test.

    First = earliest completed_at, ties broken by the lower id. Picked in Python so the
    same code runs on Postgres and on the SQLite test database (no DISTINCT ON). Staff
    runs (admins skip the access code, e.g. to check a mock before release) never count.
    """
    rows = (
        await db.execute(
            select(
                TestAttempt.user_id,
                TestAttempt.id,
                TestAttempt.completed_at,
                TestAttempt.reading_writing_scaled_score,
                TestAttempt.math_scaled_score,
                TestAttempt.total_score,
                TestAttempt.domain_breakdown,
            )
            .join(User, User.id == TestAttempt.user_id)
            .where(
                TestAttempt.test_id == test_id,
                TestAttempt.status == AttemptStatus.COMPLETED,
                TestAttempt.reading_writing_scaled_score.is_not(None),
                TestAttempt.math_scaled_score.is_not(None),
                User.role == UserRole.STUDENT,
            )
        )
    ).all()

    def order(row: Row) -> tuple[bool, datetime | None, int]:
        # A missing completed_at sorts last and is never compared with a real one
        return (row.completed_at is None, row.completed_at, row.id)

    firsts: dict[int, Row] = {}
    for row in rows:
        if not is_mock_sitting(row.domain_breakdown):
            continue
        best = firsts.get(row.user_id)
        if best is None or order(row) < order(best):
            firsts[row.user_id] = row

    return [
        _scores(row.total_score, row.reading_writing_scaled_score, row.math_scaled_score)
        for row in firsts.values()
    ]


def student_name(user: User) -> str:
    return (user.full_name or "").strip() or user.email.split("@")[0]


def certificate_verification(attempt: TestAttempt, user: User) -> CertificateVerification:
    """The public face of an eligible attempt's certificate (attempt.test must be loaded)."""
    total, rw, math = _scores(
        attempt.total_score, attempt.reading_writing_scaled_score, attempt.math_scaled_score
    )
    return CertificateVerification(
        certificate_id=make_certificate_id(attempt.id),
        student_name=student_name(user),
        test_title=attempt.test.title,
        issued_at=attempt.completed_at or attempt.started_at,
        total_score=total,
        reading_writing_score=rw,
        math_score=math,
    )


async def build_score_report(
    db: AsyncSession, attempt: TestAttempt, user: User
) -> ScoreReport | None:
    """The score report for an attempt, or None when it doesn't qualify for one."""
    if not is_score_report_eligible(attempt):
        return None

    certificate = certificate_verification(attempt, user)
    population = await first_attempt_scores(db, attempt.test_id)
    takers = len(population)

    percentiles: dict[str, int | None] = {
        "total_percentile": None,
        "reading_writing_percentile": None,
        "math_percentile": None,
    }
    if takers >= MIN_TAKERS_FOR_PERCENTILES:
        percentiles = {
            "total_percentile": percentile(
                certificate.total_score, [total for total, _, _ in population]
            ),
            "reading_writing_percentile": percentile(
                certificate.reading_writing_score, [rw for _, rw, _ in population]
            ),
            "math_percentile": percentile(
                certificate.math_score, [math for _, _, math in population]
            ),
        }

    return ScoreReport(
        **certificate.model_dump(),
        **percentiles,
        takers_count=takers,
    )
