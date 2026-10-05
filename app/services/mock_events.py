"""What the mock queue and the sitting clock share: moving an entry and logging the move
(mock-test-prompt.md R19, R20), and reading back the times they store.

Every move of an entry is a conditional UPDATE, so two requests racing on one entry
settle on one state, and every move is logged as a MockEvent. `mock_queue` imports these
under their old names (`_log`, `_move`); `sitting_db` uses them for the clock's steps.
"""

from collections.abc import Collection
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import wallclock
from app.models import MockEntry, MockEvent
from app.models.mock import MockEntryStatus, MockEventKind
from app.schemas.mock_queue import REASON_MAX


def utc(value: datetime) -> datetime:
    """SQLite hands datetimes back without a zone; they were stored in UTC."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def utc_or_none(value: datetime | None) -> datetime | None:
    return utc(value) if value is not None else None


def log(
    db: AsyncSession,
    entry_id: int,
    kind: MockEventKind,
    actor_id: int | None = None,
    note: str | None = None,
    at: datetime | None = None,
) -> None:
    """Log a move of the entry. A clock event passes `at`, the time it should have
    happened, which can be earlier than the request that walked the clock there."""
    db.add(
        MockEvent(
            entry_id=entry_id,
            kind=kind.value,
            actor_id=actor_id,
            note=note[:REASON_MAX] if note else None,
            created_at=at or wallclock.now(),
        )
    )


async def move(
    db: AsyncSession,
    entry: MockEntry,
    allowed: Collection[MockEntryStatus],
    to: MockEntryStatus,
    **values: Any,
) -> bool:
    """Move the entry to `to` if it is still in one of `allowed`.

    Either way the entry is re-read, so on False the caller sees the state that won.
    """
    result = await db.execute(
        update(MockEntry)
        .where(MockEntry.id == entry.id, MockEntry.status.in_([s.value for s in allowed]))
        .values(status=to.value, **values)
        .execution_options(synchronize_session=False)
    )
    await db.refresh(entry)
    return bool(result.rowcount)  # type: ignore[attr-defined]
