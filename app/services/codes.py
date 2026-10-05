"""Unique codes, and one resolver for everything a student can type into "Have a code?".

Mock access codes and poll codes share one namespace, so a code always means one
thing. New codes are 6 characters; the 8-character mock codes made before this
still resolve.
"""

from typing import Literal

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.codes import random_code
from app.models import MockEntry, Poll, Test

# Collisions are about one in a billion per draw. Each table's unique constraint backs
# this up within that table; across mocks and polls only this check keeps codes apart.
MAX_TRIES = 8


class CodeSpaceExhaustedError(RuntimeError):
    """Every draw collided, which only happens if the code space is nearly full."""


async def _taken(db: AsyncSession, *conditions: object) -> bool:
    for condition in conditions:
        if (await db.execute(select(exists().where(condition)))).scalar():  # type: ignore[arg-type]
            return True
    return False


async def new_access_code(db: AsyncSession) -> str:
    """A code no mock and no poll uses."""
    for _ in range(MAX_TRIES):
        code = random_code()
        if not await _taken(db, Test.mock_code == code, Poll.access_code == code):
            return code
    raise CodeSpaceExhaustedError("Could not find a free access code")


async def new_display_id(db: AsyncSession) -> str:
    """A sitting ID no entry in any mock uses."""
    for _ in range(MAX_TRIES):
        code = random_code()
        if not await _taken(db, MockEntry.display_id == code):
            return code
    raise CodeSpaceExhaustedError("Could not find a free sitting ID")


async def resolve_code(
    db: AsyncSession, code: str
) -> tuple[Literal["mock"], Test] | tuple[Literal["poll"], Poll] | None:
    """The open mock or active poll behind a normalised code, or None.

    Callers answer every miss the same way, so a response never confirms that a
    code exists for a draft, closed or unpublished mock.
    """
    if not code:
        return None
    test = (
        await db.execute(
            select(Test).where(
                Test.mock_code == code,
                Test.is_mock == True,  # noqa: E712
                Test.mock_status == "active",
                Test.is_published == True,  # noqa: E712
            )
        )
    ).scalars().first()
    if test:
        return "mock", test
    poll = (
        await db.execute(
            select(Poll).where(Poll.access_code == code, Poll.is_active == True)  # noqa: E712
        )
    ).scalars().first()
    if poll:
        return "poll", poll
    return None
