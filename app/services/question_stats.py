"""Per-question answer counters (times_answered, times_correct)."""

from collections.abc import Collection, Mapping

from sqlalchemy import case, func, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Question


async def count_answers(
    db: AsyncSession, answered_ids: Collection[int], correct_ids: Collection[int]
) -> None:
    """Add one to each question's counters, in the database: two students handing in
    the same questions at once must not overwrite each other's count."""
    for ids, column in (
        (answered_ids, Question.times_answered),
        (correct_ids, Question.times_correct),
    ):
        if ids:
            await db.execute(
                update(Question)
                .where(Question.id.in_(list(ids)))
                .values({column: func.coalesce(column, 0) + 1})
                .execution_options(synchronize_session=False)
            )


async def add_counts(
    db: AsyncSession, answered: Mapping[int, int], correct: Mapping[int, int]
) -> None:
    """`count_answers` for many hand-ins at once: each question goes up by the number of
    hand-ins it was in, one statement a counter, as for a single hand-in."""
    for counts, column in (
        (answered, Question.times_answered),
        (correct, Question.times_correct),
    ):
        if counts:
            await db.execute(
                update(Question)
                .where(Question.id.in_(list(counts)))
                .values({column: func.coalesce(column, 0) + case(dict(counts), value=Question.id)})
                .execution_options(synchronize_session=False)
            )
