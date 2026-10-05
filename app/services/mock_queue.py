"""A mock sitting from the student's entry to the close (mock-test-prompt.md R5, R15, R16,
R19, R20).

A student joins an open paper with its code and gets an entry. Staff let the entry in
(a paper without a queue lets everyone in), the student starts, which opens the
attempt, and the close hands in everyone still writing. Every move of an entry is a
conditional UPDATE, so two staff clicks, or a staff click racing the student, settle on
one state; every move is logged as a MockEvent.

Lock order, so no two requests wait on each other: the test row first (FOR UPDATE to
launch or close, FOR SHARE for everything else that changes entries), then the
student's user row, then a sitting's attempt row before its entry row. Nothing here
commits; the endpoint commits once.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core import wallclock
from app.core.deps import ADMIN_ROLES
from app.models import MockEntry, ModuleResult, Test, TestAttempt, User
from app.models.enums import AttemptStatus, SATModule
from app.models.mock import TERMINAL_ENTRY_STATUSES, MockEntryStatus, MockEventKind
from app.schemas.mock_queue import (
    MockEntryState,
    QueueCounts,
    QueuePaper,
    QueueResponse,
    QueueRow,
)
from app.services import attempt_flow, paper_import, sitting, sitting_db
from app.services.codes import new_access_code, new_display_id
from app.services.mock_events import log as _log
from app.services.mock_events import move as _move
from app.services.mock_events import utc, utc_or_none
from app.services.mock_gate import MOCK_CLOSED, MOCK_DRAFT, MOCK_OPEN, review_opens_on_submit
from app.services.score_report_service import is_mock_sitting
from app.services.sitting import GRACE, paper_minutes

CLOSED_FOR_GOOD = "A closed mock stays closed. Duplicate it for another sitting."
NOT_OPEN = "The mock is not open"
NO_CALL = "This mock was created without a video call"
NEEDS_CALL = "This mock has a video call. Add the call link to launch it."
LAUNCH_FIRST = "Launch the mock before closing it."
JOIN_FIRST = "Join the mock with its code first."
NO_OPEN_MOCK = "No open mock has that code"

QUEUE_LIMIT = 1000

WAITING = MockEntryStatus.WAITING
APPROVED = MockEntryStatus.APPROVED
IN_PROGRESS = MockEntryStatus.IN_PROGRESS
SUBMITTED = MockEntryStatus.SUBMITTED
REFUSED = MockEntryStatus.REFUSED
EXPIRED = MockEntryStatus.EXPIRED

_START_REFUSED = {
    WAITING: "You haven't been let in yet.",
    REFUSED: "Your entry was refused.",
    EXPIRED: "This sitting has closed.",
    SUBMITTED: "You've already handed in.",
}

# How a 409 names the entry's current status
_STATUS_WORDS = {
    WAITING: "waiting",
    APPROVED: "let in",
    IN_PROGRESS: "in progress",
    SUBMITTED: "handed in",
    REFUSED: "refused",
    EXPIRED: "expired",
}


def _conflict(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)


def _refused_move(entry: MockEntry, action: str) -> HTTPException:
    word = _STATUS_WORDS.get(MockEntryStatus(entry.status), entry.status)
    return _conflict(f"This entry can't be {action}: it is {word}.")


def _seconds(delta: timedelta) -> int:
    return max(0, int(delta.total_seconds()))


# === Reading ===


async def lock_paper(db: AsyncSession, test_id: int, *, share: bool) -> Test | None:
    """The test, locked, re-read and with its modules: FOR UPDATE to launch or close,
    FOR SHARE for anything that changes entries, so it waits for a close in flight."""
    return (
        await db.execute(
            select(Test)
            .where(Test.id == test_id)
            .options(selectinload(Test.modules))
            .with_for_update(read=share)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def find_entry(db: AsyncSession, test_id: int, user_id: int) -> MockEntry | None:
    return (
        await db.execute(
            select(MockEntry)
            .where(MockEntry.test_id == test_id, MockEntry.user_id == user_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def entry_of_test(db: AsyncSession, test_id: int, entry_id: int) -> MockEntry:
    """An entry by id for staff; one of another paper is not found."""
    entry = (
        await db.execute(
            select(MockEntry)
            .where(MockEntry.id == entry_id, MockEntry.test_id == test_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Entry not found")
    return entry


async def _expire_unstarted(db: AsyncSession, test_id: int, actor_id: int | None) -> int:
    """Every waiting or let-in entry of the paper becomes expired, each one logged."""
    expired = (
        (
            await db.execute(
                update(MockEntry)
                .where(
                    MockEntry.test_id == test_id,
                    MockEntry.status.in_([WAITING.value, APPROVED.value]),
                )
                .values(status=EXPIRED.value)
                .returning(MockEntry.id)
                .execution_options(synchronize_session=False)
            )
        )
        .scalars()
        .all()
    )
    for entry_id in expired:
        _log(db, entry_id, MockEventKind.EXPIRED, actor_id)
    return len(expired)


async def settle(db: AsyncSession, entry: MockEntry, test: Test) -> None:
    """Settle on read: a waiting or let-in entry of a closed paper has expired, and a
    sitting under way walks forward through the deadlines and the break it has passed
    (R17, R18), each step at the time it should have happened.

    `test` has its modules loaded.
    """
    if entry.status == IN_PROGRESS and entry.attempt_id is not None:
        attempt = await db.get(TestAttempt, entry.attempt_id, populate_existing=True)
        if attempt is not None and sitting_db.is_due(attempt, wallclock.now()):
            s = await sitting_db.load_sitting(db, test, entry)
            sitting.settle(s.clock, s.route, wallclock.now())
            await sitting_db.write_back(db, s)
            await db.refresh(entry)
        return
    if test.mock_status != MOCK_CLOSED or entry.status not in (WAITING, APPROVED):
        return
    if await _move(db, entry, (WAITING, APPROVED), EXPIRED):
        _log(db, entry.id, MockEventKind.EXPIRED)


async def settle_paper(db: AsyncSession, test: Test) -> None:
    """`settle` for every entry of the paper at once, before the queue is read: the
    sittings whose clock has passed a deadline or the break's end are walked, in
    attempt order, so two readers never wait on each other."""
    if test.mock_status == MOCK_CLOSED:
        await _expire_unstarted(db, test.id, None)
    now = wallclock.now()
    cutoff = now - GRACE
    overdue = (
        (
            await db.execute(
                select(MockEntry)
                .join(TestAttempt, TestAttempt.id == MockEntry.attempt_id)
                .where(
                    MockEntry.test_id == test.id,
                    MockEntry.status == IN_PROGRESS.value,
                    TestAttempt.status == AttemptStatus.IN_PROGRESS,
                    or_(
                        TestAttempt.module_deadline_at < cutoff,
                        TestAttempt.on_break_until <= now,
                        TestAttempt.deadline_at < cutoff,
                    ),
                )
                .order_by(TestAttempt.id)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    if not overdue:
        return
    modules = {m.id: m for m in await paper_import.load_modules(db, test.id)}
    walked = []
    for entry in overdue:
        s = await sitting_db.load_sitting(db, test, entry, modules=modules)
        sitting.settle(s.clock, s.route, wallclock.now())
        await sitting_db.write_back(db, s, count=False)
        await db.refresh(entry)
        walked.append(s)
    # The questions after the last attempt, so no student waits on the walk's counters
    await sitting_db.count_walked(db, walked)


def touch(entry: MockEntry) -> None:
    """The student was here. Set last, since a move re-reads the entry."""
    entry.last_seen_at = wallclock.now()


async def _loose_sittings(db: AsyncSession, test_id: int) -> list[int]:
    """In-progress mock sittings of the paper with no entry: started before the queue.

    An admin's own preview is not a sitting, so it neither holds up the release nor is
    handed in at the close.
    """
    rows = (
        await db.execute(
            select(TestAttempt.id, TestAttempt.domain_breakdown)
            .join(User, User.id == TestAttempt.user_id)
            .outerjoin(MockEntry, MockEntry.attempt_id == TestAttempt.id)
            .where(
                TestAttempt.test_id == test_id,
                TestAttempt.status == AttemptStatus.IN_PROGRESS,
                MockEntry.id.is_(None),
                User.role.not_in(list(ADMIN_ROLES)),
            )
        )
    ).all()
    return [attempt_id for attempt_id, breakdown in rows if is_mock_sitting(breakdown)]


async def still_sitting(db: AsyncSession, test_id: int) -> int:
    """Students whose sitting of the paper is still under way (the release gate)."""
    entries = await db.scalar(
        select(func.count())
        .select_from(MockEntry)
        .where(MockEntry.test_id == test_id, MockEntry.status == IN_PROGRESS.value)
    )
    return (entries or 0) + len(await _loose_sittings(db, test_id))


async def people_ahead(db: AsyncSession, entry: MockEntry) -> int | None:
    """The entry's place in the waiting queue, counting from 1; None unless waiting."""
    if entry.status != WAITING:
        return None
    ahead = await db.scalar(
        select(func.count())
        .select_from(MockEntry)
        .where(
            MockEntry.test_id == entry.test_id,
            MockEntry.status == WAITING.value,
            or_(
                MockEntry.created_at < entry.created_at,
                and_(MockEntry.created_at == entry.created_at, MockEntry.id < entry.id),
            ),
        )
    )
    return (ahead or 0) + 1


# === The paper ===


async def launch(db: AsyncSession, test: Test, meeting_url: str | None, actor: User) -> list[str]:
    """R15: open a draft paper to students, or change an open paper's call link.

    `test` is locked FOR UPDATE and `meeting_url` already checked by the schema.
    Returns the partial-route notes the paper launches with.
    """
    if test.mock_status == MOCK_CLOSED:
        raise _conflict(CLOSED_FOR_GOOD)
    if meeting_url and not test.require_call:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=NO_CALL)
    if test.require_call and not meeting_url:
        raise _conflict(NEEDS_CALL)

    modules = await paper_import.load_modules(db, test.id)
    state = paper_import.paper_state(test, modules, entered=False)
    if test.mock_status == MOCK_OPEN:
        test.meeting_url = meeting_url
        return list(state["notes"])
    if state["blocks"]:
        raise _conflict("Can't launch yet: " + "; ".join(state["blocks"]))

    values: dict[str, Any] = {
        "mock_status": MOCK_OPEN,
        "launched_at": test.launched_at or wallclock.now(),
        "closed_at": None,
        # The code resolves only for a published mock
        "is_published": True,
        "meeting_url": meeting_url,
    }
    if not test.mock_code:
        values["mock_code"] = await new_access_code(db)
    moved = await db.execute(
        update(Test)
        .where(Test.id == test.id, or_(Test.mock_status.is_(None), Test.mock_status == MOCK_DRAFT))
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    await db.refresh(test, attribute_names=[*values, "updated_at"])
    if not moved.rowcount:  # type: ignore[attr-defined]
        raise _conflict(CLOSED_FOR_GOOD if test.mock_status == MOCK_CLOSED else NOT_OPEN)
    return list(state["notes"])


@dataclass
class CloseResult:
    handed_in: int
    expired: int


async def close(db: AsyncSession, test: Test, actor: User) -> CloseResult:
    """R20: close the paper and hand in everyone still writing, in one transaction.

    `test` is locked FOR UPDATE with its modules loaded. Closing a closed paper does
    nothing.
    """
    if test.mock_status == MOCK_CLOSED:
        return CloseResult(0, 0)
    if test.mock_status != MOCK_OPEN:
        raise _conflict(LAUNCH_FIRST)
    now = wallclock.now()
    moved = await db.execute(
        update(Test)
        .where(Test.id == test.id, Test.mock_status == MOCK_OPEN)
        .values(mock_status=MOCK_CLOSED, closed_at=now)
        .execution_options(synchronize_session=False)
    )
    await db.refresh(test, attribute_names=["mock_status", "closed_at", "updated_at"])
    if not moved.rowcount:  # type: ignore[attr-defined]
        if test.mock_status == MOCK_CLOSED:
            return CloseResult(0, 0)
        raise _conflict(LAUNCH_FIRST)

    expired = await _expire_unstarted(db, test.id, actor.id)
    handed_in, stranded = await _hand_in_everyone(db, test, now, actor)
    return CloseResult(handed_in, expired + stranded)


async def _hand_in_everyone(
    db: AsyncSession, test: Test, now: datetime, actor: User
) -> tuple[int, int]:
    """Finish every sitting still under way at the close: (handed in, expired entries)."""
    writing = (
        (
            await db.execute(
                select(MockEntry)
                .where(MockEntry.test_id == test.id, MockEntry.status == IN_PROGRESS.value)
                .order_by(MockEntry.id)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    by_attempt = {e.attempt_id: e for e in writing if e.attempt_id is not None}
    attempt_ids = sorted({*by_attempt, *await _loose_sittings(db, test.id)})
    modules = {m.id: m for m in await paper_import.load_modules(db, test.id)} if attempt_ids else {}

    # A hand-in in flight holds its attempt's row: wait for it, then take the state it
    # left. In id order, so two closes could never wait on each other.
    handed_in: set[int] = set()
    walked = []
    for attempt_id in attempt_ids:
        s = await sitting_db.load_sitting(
            db, test, by_attempt.get(attempt_id), attempt_id, modules=modules
        )
        if s.attempt.status != AttemptStatus.IN_PROGRESS:
            continue
        await _hand_in_at_close(db, s, now, actor)
        handed_in.add(attempt_id)
        walked.append(s)

    stranded = 0
    for entry in writing:
        if entry.attempt_id in handed_in:
            continue
        attempt_status = None
        if entry.attempt_id is not None:
            attempt_status = await db.scalar(
                select(TestAttempt.status).where(TestAttempt.id == entry.attempt_id)
            )
        if attempt_status == AttemptStatus.COMPLETED:
            # Handed in by the student while the close waited
            if await _move(db, entry, (IN_PROGRESS,), SUBMITTED):
                _log(db, entry.id, MockEventKind.SUBMITTED)
        elif await _move(db, entry, (IN_PROGRESS,), EXPIRED):
            _log(db, entry.id, MockEventKind.EXPIRED, actor.id)
            stranded += 1
    # The questions last, after every attempt and entry (sitting_db.count_walked)
    await sitting_db.count_walked(db, walked)
    return len(handed_in), stranded


async def _hand_in_at_close(
    db: AsyncSession, s: sitting_db.Sitting, now: datetime, actor: User
) -> None:
    """Walk the sitting to the close, then mark the module the student is in with the
    answers the server holds, even none, and finish there (R20): modules not reached
    get no result and a section never reached no score. The entry is handed in with it.
    """
    if s.clock.started_at is None:
        # A sitting from before the clock was kept: its time ran from its start
        sitting.start(s.clock, s.route, utc(s.attempt.started_at))
    # What the clock did on its own first, so a deadline it passed is nobody's doing
    sitting.settle(s.clock, s.route, now)
    await sitting_db.write_back(db, s, count=False)
    sitting.close_out(s.clock, s.route, now)
    # The caller counts the questions once every sitting is handed in
    await sitting_db.write_back(db, s, actor_id=actor.id, note="The mock closed", count=False)


# === The student ===


async def join(db: AsyncSession, test: Test, user: User) -> MockEntry:
    """R16: the student's entry to an open paper; joining again returns it as it is.

    `test` is open and locked FOR SHARE.
    """
    existing = await find_entry(db, test.id, user.id)
    if existing is not None:
        return existing
    queued = test.require_queue
    for _ in range(3):
        entry = MockEntry(
            test_id=test.id,
            user_id=user.id,
            display_id=await new_display_id(db),
            status=(WAITING if queued else APPROVED).value,
            decided_at=None if queued else wallclock.now(),
        )
        try:
            async with db.begin_nested():
                db.add(entry)
                await db.flush()
        except IntegrityError:
            # A double tap that won the race, or a sitting ID drawn twice at once
            existing = await find_entry(db, test.id, user.id)
            if existing is not None:
                return existing
            continue
        _log(db, entry.id, MockEventKind.ENTERED, user.id)
        if not queued:
            _log(db, entry.id, MockEventKind.APPROVED)
        return entry
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Couldn't join the mock just now. Try again.",
    )


async def start(db: AsyncSession, test: Test, user: User) -> tuple[MockEntry, TestAttempt]:
    """R16: begin the sitting of an entry staff let in; starting again returns it.

    `test` is locked FOR SHARE with its modules loaded. Starts of one student are
    serialised on their user row, as every mock start is.
    """
    await attempt_flow.require_profile(db, user)
    await db.execute(select(User.id).where(User.id == user.id).with_for_update())
    entry = await find_entry(db, test.id, user.id)
    if entry is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=JOIN_FIRST)
    await settle(db, entry, test)

    running = await _running_attempt(db, entry)
    if running is not None:
        return entry, await _run_clock(db, test, entry)
    if entry.status != APPROVED:
        raise _conflict(
            _START_REFUSED.get(MockEntryStatus(entry.status), "This sitting has already started.")
        )
    if test.mock_status != MOCK_OPEN:
        raise _conflict(NOT_OPEN)

    # One sitting per student: a finished one refuses, one started before the queue
    # carries on under this entry
    resume = await attempt_flow.settle_mock_start(db, user, test)
    if not await _move(db, entry, (APPROVED,), IN_PROGRESS):
        running = await _running_attempt(db, entry)
        if running is not None:
            return entry, await _run_clock(db, test, entry)
        raise _conflict(
            _START_REFUSED.get(MockEntryStatus(entry.status), "This sitting has already started.")
        )

    attempt = resume or await attempt_flow.open_attempt(db, test, user.id, test.modules)
    entry.attempt_id = attempt.id
    _log(db, entry.id, MockEventKind.STARTED, user.id)
    await db.flush()
    return entry, await _run_clock(db, test, entry)


async def _run_clock(db: AsyncSession, test: Test, entry: MockEntry) -> TestAttempt:
    """Start the sitting's clock with its first module (H9), from when the attempt
    began, unless it runs already, and walk it to now: a sitting resumed from before
    the queue has had its time running all along."""
    s = await sitting_db.load_sitting(db, test, entry)
    if s.clock.started_at is None:
        sitting.start(s.clock, s.route, utc(s.attempt.started_at))
    sitting.settle(s.clock, s.route, wallclock.now())
    # No actor: the start is logged above, and the walk is the clock's own
    await sitting_db.write_back(db, s)
    await db.refresh(entry)
    return s.attempt


async def _running_attempt(db: AsyncSession, entry: MockEntry) -> TestAttempt | None:
    if entry.status != IN_PROGRESS or entry.attempt_id is None:
        return None
    return await db.get(TestAttempt, entry.attempt_id, populate_existing=True)


async def record_hand_in(db: AsyncSession, attempt: TestAttempt, user: User) -> None:
    """After the student's own last hand-in: their entry is handed in too."""
    moved = (
        (
            await db.execute(
                update(MockEntry)
                .where(MockEntry.attempt_id == attempt.id, MockEntry.status == IN_PROGRESS.value)
                .values(status=SUBMITTED.value)
                .returning(MockEntry.id)
                .execution_options(synchronize_session=False)
            )
        )
        .scalars()
        .all()
    )
    for entry_id in moved:
        _log(db, entry_id, MockEventKind.SUBMITTED, user.id)


async def fullscreen_exit(db: AsyncSession, test_id: int, user: User) -> None:
    """Count an exit from full screen while the student is writing; otherwise nothing."""
    counted = (
        (
            await db.execute(
                update(MockEntry)
                .where(
                    MockEntry.test_id == test_id,
                    MockEntry.user_id == user.id,
                    MockEntry.status == IN_PROGRESS.value,
                )
                .values(
                    fullscreen_exits=MockEntry.fullscreen_exits + 1,
                    last_seen_at=wallclock.now(),
                )
                .returning(MockEntry.id)
                .execution_options(synchronize_session=False)
            )
        )
        .scalars()
        .all()
    )
    for entry_id in counted:
        _log(db, entry_id, MockEventKind.FULLSCREEN_EXIT, user.id)


# === Staff ===


async def approve(db: AsyncSession, test: Test, entry: MockEntry, actor: User) -> None:
    await settle(db, entry, test)
    if entry.status == APPROVED:
        return
    if test.mock_status != MOCK_OPEN:
        raise _conflict(NOT_OPEN)
    now = wallclock.now()
    if await _move(db, entry, (WAITING,), APPROVED, decided_at=now, decided_by_id=actor.id):
        _log(db, entry.id, MockEventKind.APPROVED, actor.id)
    elif entry.status != APPROVED:
        raise _refused_move(entry, "let in")


async def bulk_approve(
    db: AsyncSession, test: Test, entry_ids: list[int], actor: User
) -> tuple[int, int]:
    """Let in every listed entry of this paper that is waiting: (approved, skipped)."""
    if test.mock_status != MOCK_OPEN:
        raise _conflict(NOT_OPEN)
    approved = (
        (
            await db.execute(
                update(MockEntry)
                .where(
                    MockEntry.id.in_(entry_ids),
                    MockEntry.test_id == test.id,
                    MockEntry.status == WAITING.value,
                )
                .values(status=APPROVED.value, decided_at=wallclock.now(), decided_by_id=actor.id)
                .returning(MockEntry.id)
                .execution_options(synchronize_session=False)
            )
        )
        .scalars()
        .all()
    )
    for entry_id in approved:
        _log(db, entry_id, MockEventKind.APPROVED, actor.id)
    return len(approved), len(entry_ids) - len(approved)


async def refuse(
    db: AsyncSession, test: Test, entry: MockEntry, reason: str | None, actor: User
) -> None:
    await settle(db, entry, test)
    if entry.status == REFUSED:
        return
    now = wallclock.now()
    if await _move(
        db,
        entry,
        (WAITING, APPROVED),
        REFUSED,
        refusal_reason=reason,
        decided_at=now,
        decided_by_id=actor.id,
    ):
        _log(db, entry.id, MockEventKind.REFUSED, actor.id, reason)
    elif entry.status != REFUSED:
        raise _refused_move(entry, "refused")


async def reopen(db: AsyncSession, test: Test, entry: MockEntry, actor: User) -> None:
    await settle(db, entry, test)
    if entry.status == WAITING:
        return
    if test.mock_status != MOCK_OPEN:
        raise _conflict(NOT_OPEN)
    if await _move(
        db, entry, (REFUSED,), WAITING, refusal_reason=None, decided_at=None, decided_by_id=None
    ):
        _log(db, entry.id, MockEventKind.REOPENED, actor.id)
    elif entry.status != WAITING:
        raise _refused_move(entry, "reopened")


async def extend(
    db: AsyncSession,
    test: Test,
    entry: MockEntry,
    minutes: int,
    reason: str | None,
    actor: User,
) -> None:
    """Extra time for one student. Before the start it lengthens the sitting they will
    get; while they write it moves the paper's deadline and the open module's by its
    share (sitting.extend)."""
    added = False
    if entry.attempt_id is None:
        # A start in flight holds the student's row until it commits: wait it out and read
        # the entry again, since an UPDATE that waited on the entry would keep it locked
        # even where it no longer matches. Key share holds up only a start, not the row's
        # other writers.
        await db.execute(
            select(User.id)
            .where(User.id == entry.user_id)
            .with_for_update(read=True, key_share=True)
        )
        await db.refresh(entry)
    if entry.attempt_id is None:
        await settle(db, entry, test)
        # Only while there is no attempt: a student who has started is left to the
        # attempt-first path below, the entry unwritten
        added = await _add_minutes(
            db,
            entry,
            minutes,
            MockEntry.attempt_id.is_(None),
            MockEntry.status.in_([WAITING.value, APPROVED.value, IN_PROGRESS.value]),
        )
    s = None
    if not added and entry.status == IN_PROGRESS and entry.attempt_id is not None:
        # The attempt before the entry, as a hand-in takes them, so the two never wait on
        # each other. The clock is walked to now under the lock: a deadline or the break's
        # end passed while this request waited is the clock's, not extended away.
        s = await sitting_db.load_sitting(db, test, entry)
        sitting.settle(s.clock, s.route, wallclock.now())
        await sitting_db.write_back(db, s)
        await db.refresh(entry)
        added = await _add_minutes(
            db,
            entry,
            minutes,
            MockEntry.attempt_id == s.attempt.id,
            MockEntry.status == IN_PROGRESS.value,
        )
    if not added:
        raise _refused_move(entry, "given extra time")
    if s is not None:
        # A finished clock takes no time; the clock was read before the minutes went in
        sitting.extend(s.clock, s.route, minutes)
        await sitting_db.write_back(db, s)
    note = f"+{minutes} min" + (f": {reason}" if reason else "")
    _log(db, entry.id, MockEventKind.EXTENDED, actor.id, note)


async def _add_minutes(db: AsyncSession, entry: MockEntry, minutes: int, *where: Any) -> bool:
    """Add the minutes to the entry if it still matches `where`. Either way the entry is
    re-read, so on False the caller sees the state that won."""
    result = await db.execute(
        update(MockEntry)
        .where(MockEntry.id == entry.id, *where)
        .values(extension_minutes=MockEntry.extension_minutes + minutes)
        .execution_options(synchronize_session=False)
    )
    await db.refresh(entry)
    return bool(result.rowcount)  # type: ignore[attr-defined]


# === What the pages show ===


def _module_count(test: Test) -> tuple[int, int]:
    """(modules one student sits, sections) of the paper."""
    sections = {m.section for m in test.modules}
    count = sum(
        2 if any(m.section == s and m.module == SATModule.MODULE_2 for m in test.modules) else 1
        for s in sections
    )
    return count, len(sections)


async def entry_state(db: AsyncSession, test: Test, entry: MockEntry) -> MockEntryState:
    """The student's lobby. `test` has its modules loaded."""
    now = wallclock.now()
    attempt = (
        await db.get(TestAttempt, entry.attempt_id, populate_existing=True)
        if entry.attempt_id
        else None
    )
    module_count, section_count = _module_count(test)
    break_minutes = paper_import.effective_break(test)
    total = paper_minutes(test.modules, break_minutes) if test.modules else 0
    status_ = MockEntryStatus(entry.status)
    # The clock's own fields only while the sitting is under way
    running = attempt if status_ == IN_PROGRESS else None
    return MockEntryState(
        test_id=test.id,
        title=test.title,
        status=status_.value,
        display_id=entry.display_id,
        paper_status=test.mock_status or MOCK_DRAFT,
        require_queue=test.require_queue,
        require_call=test.require_call,
        meeting_url=(
            test.meeting_url
            if test.mock_status == MOCK_OPEN and status_ not in TERMINAL_ENTRY_STATUSES
            else None
        ),
        people_ahead=await people_ahead(db, entry),
        joined_at=utc(entry.created_at),
        decided_at=utc_or_none(entry.decided_at),
        refusal_reason=entry.refusal_reason,
        attempt_id=entry.attempt_id,
        extension_minutes=entry.extension_minutes,
        module_count=module_count,
        section_count=section_count,
        break_minutes=break_minutes if section_count > 1 else 0,
        total_minutes=total + entry.extension_minutes,
        calculator_allowed=test.calculator_allowed,
        review_on_submit=review_opens_on_submit(test),
        started_at=utc_or_none(attempt.started_at) if attempt else None,
        deadline_at=utc_or_none(attempt.deadline_at) if attempt else None,
        remaining_seconds=sitting_db.remaining(attempt, entry, test, now),
        phase=sitting_db.stored_phase(running) if running else None,
        module_deadline_at=utc_or_none(running.module_deadline_at) if running else None,
        on_break_until=utc_or_none(running.on_break_until) if running else None,
        server_now=now,
    )


def _queue_row(
    test: Test,
    entry: MockEntry,
    full_name: str | None,
    email: str,
    attempt: TestAttempt | None,
    answered_so_far: dict[int, int],
    now: datetime,
) -> QueueRow:
    status_ = MockEntryStatus(entry.status)
    joined = utc(entry.created_at)
    decided = utc_or_none(entry.decided_at)
    started = utc_or_none(attempt.started_at) if attempt else None
    if status_ in (WAITING, APPROVED, REFUSED):
        waited_until = decided or now
    else:
        # Expired while waiting: they waited until the close
        waited_until = started or decided or utc_or_none(test.closed_at) or now

    answered = None
    remaining = None
    if attempt is not None:
        if attempt.status == AttemptStatus.COMPLETED and attempt.answered_count is not None:
            answered = attempt.answered_count
        else:
            answered = answered_so_far.get(attempt.id, 0)
        remaining = sitting_db.remaining(attempt, entry, test, now)

    name = (full_name or "").strip() or email.split("@", 1)[0]
    return QueueRow(
        entry_id=entry.id,
        display_id=entry.display_id,
        name=name,
        status=status_.value,
        extension_minutes=entry.extension_minutes,
        is_auto_submitted=bool(attempt and attempt.is_auto_submitted),
        refusal_reason=entry.refusal_reason,
        joined_at=joined,
        decided_at=decided,
        waited_seconds=_seconds(waited_until - joined),
        answered=answered,
        remaining_seconds=remaining,
        started_at=started,
        submitted_at=utc_or_none(attempt.completed_at) if attempt else None,
        last_seen_at=utc_or_none(entry.last_seen_at),
        fullscreen_exits=entry.fullscreen_exits,
        attempt_id=entry.attempt_id,
    )


def _queue_select() -> Any:
    return (
        select(MockEntry, User.full_name, User.email, TestAttempt)
        .join(User, User.id == MockEntry.user_id)
        .outerjoin(TestAttempt, TestAttempt.id == MockEntry.attempt_id)
        .execution_options(populate_existing=True)
    )


async def _answered_so_far(db: AsyncSession, attempts: list[TestAttempt]) -> dict[int, int]:
    """Questions answered in the modules handed in so far, per unfinished attempt."""
    ids = [a.id for a in attempts if a.status != AttemptStatus.COMPLETED]
    if not ids:
        return {}
    rows = await db.execute(
        select(ModuleResult.attempt_id, func.coalesce(func.sum(ModuleResult.answered_count), 0))
        .where(ModuleResult.attempt_id.in_(ids))
        .group_by(ModuleResult.attempt_id)
    )
    return {attempt_id: int(total) for attempt_id, total in rows.all()}


async def queue_row(db: AsyncSession, test: Test, entry: MockEntry) -> QueueRow:
    """One row of the staff queue, as an action leaves it."""
    row = (await db.execute(_queue_select().where(MockEntry.id == entry.id))).one()
    _, full_name, email, attempt = row
    so_far = await _answered_so_far(db, [attempt] if attempt is not None else [])
    return _queue_row(test, entry, full_name, email, attempt, so_far, wallclock.now())


def _like(text: str) -> str:
    escaped = text.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


async def queue(db: AsyncSession, test: Test, tab: str, q: str | None) -> QueueResponse:
    """R19: the staff list of the paper's entries. A search overrides the tab.

    The caller walks the paper first (`settle_paper`) and commits the walk.
    """
    now = wallclock.now()

    counted = dict(
        (
            await db.execute(
                select(MockEntry.status, func.count())
                .where(MockEntry.test_id == test.id)
                .group_by(MockEntry.status)
            )
        ).all()
    )
    counts = QueueCounts(
        **{s.value: int(counted.get(s.value, 0)) for s in MockEntryStatus},
        all=int(sum(counted.values())),
    )

    stmt = _queue_select().where(MockEntry.test_id == test.id)
    search = (q or "").strip()
    if search:
        pattern = _like(search)
        stmt = stmt.where(
            or_(
                func.lower(MockEntry.display_id).like(pattern, escape="\\"),
                func.lower(func.coalesce(User.full_name, "")).like(pattern, escape="\\"),
            )
        )
    elif tab != "all":
        stmt = stmt.where(MockEntry.status == tab)
    found = (
        await db.execute(stmt.order_by(MockEntry.created_at, MockEntry.id).limit(QUEUE_LIMIT + 1))
    ).all()
    truncated = len(found) > QUEUE_LIMIT
    found = found[:QUEUE_LIMIT]
    so_far = await _answered_so_far(db, [row[3] for row in found if row[3] is not None])

    return QueueResponse(
        paper=QueuePaper(
            test_id=test.id,
            title=test.title,
            mock_status=test.mock_status,
            mock_code=test.mock_code,
            require_queue=test.require_queue,
            require_call=test.require_call,
            meeting_url=test.meeting_url,
            launched_at=utc_or_none(test.launched_at),
            closed_at=utc_or_none(test.closed_at),
            review_released=test.review_released,
        ),
        counts=counts,
        rows=[
            _queue_row(test, entry, full_name, email, attempt, so_far, now)
            for entry, full_name, email, attempt in found
        ],
        server_now=now,
        truncated=truncated,
    )
