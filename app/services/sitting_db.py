"""The sitting clock on the database (mock-test-prompt.md R17, R18, R20).

`sitting` is pure. This module reads a sitting's clock off its attempt row, gives the
clock a `Route` over the paper that marks modules with the answers the server holds,
and writes a walk back: the attempt's clock fields, a MockEvent for each step at the
time it happened, and the finish with the entry's hand-in. Nothing here commits; the
caller owns the transaction.

A caller that acts for someone walks the clock to now and writes that back first, with
no actor, then makes its own move and writes again with its actor: the deadlines the
clock passed on its own are nobody's doing.
"""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from app.models import MockEntry, ModuleResult, Test, TestAttempt, TestModule
from app.models.enums import AttemptStatus, SATSection
from app.models.mock import MockEntryStatus, MockEventKind
from app.services import attempt_flow, paper_import, routing, sitting
from app.services.analytics_service import AnalyticsService
from app.services.mock_events import log, move, utc, utc_or_none
from app.services.question_stats import add_counts, count_answers
from app.services.sitting import GRACE, Clock, module_length

# The clock's steps an entry's log records. The start is logged by the queue's start,
# and the finish here with the entry's move, once the move lands.
_LOGGED = {
    "module_submitted": MockEventKind.MODULE_SUBMITTED,
    "break_started": MockEventKind.BREAK_STARTED,
    "break_ended": MockEventKind.BREAK_ENDED,
}


class DbRoute:
    """The paper as the clock sees it: module lengths, marking and the next module."""

    def __init__(
        self,
        db: AsyncSession,
        test: Test,
        attempt: TestAttempt,
        modules: dict[int, TestModule],
        rows: list[ModuleResult],
    ) -> None:
        self.db = db
        self.test = test
        self.attempt = attempt
        self.modules = modules
        self.rows = rows
        self.break_minutes = paper_import.effective_break(test)
        self.tallies = {r.module_id: attempt_flow.tally(r) for r in rows}
        # The questions marked since the last write_back, for their counters
        self.answered_ids: list[int] = []
        self.correct_ids: list[int] = []
        config = (attempt.domain_breakdown or {}).get("_config", {})
        scope = config.get("scope", "full")
        # A mock is always sat whole; one module on its own has nothing after it
        self.sections: tuple[SATSection, ...] = (
            ()
            if scope == "single_module"
            else tuple(attempt_flow.SCOPE_SECTIONS.get(scope, routing.SECTION_ORDER))
        )

    def minutes(self, module_id: int) -> int:
        return self.modules[module_id].time_limit_minutes

    def section(self, module_id: int) -> SATSection:
        return self.modules[module_id].section

    def mark(self, module_id: int, at: datetime, auto: bool, seconds: int) -> None:
        module = self.modules[module_id]
        marked = attempt_flow.mark_module(
            self.db,
            self.attempt,
            module,
            attempt_flow.sheet_answers(self.attempt.answer_sheet, module),
            time_spent_seconds=seconds,
            at=at,
            auto=auto,
        )
        self.rows.append(marked.result)
        self.tallies[module_id] = attempt_flow.tally(marked.result)
        self.answered_ids.extend(marked.answered_ids)
        self.correct_ids.extend(marked.correct_ids)

    def is_marked(self, module_id: int) -> bool:
        return any(r.module_id == module_id for r in self.rows)

    def next_module(self) -> int | None:
        following = routing.next_module(list(self.test.modules), self.tallies, self.sections)
        return following.id if following is not None else None


@dataclass
class Sitting:
    test: Test  # modules loaded (test.modules)
    entry: MockEntry | None  # None for a loose sitting (started before the queue)
    attempt: TestAttempt  # locked FOR UPDATE
    modules: dict[int, TestModule]  # with their questions and passages
    rows: list[ModuleResult]  # the modules marked so far, in id order
    clock: Clock
    route: DbRoute


async def load_sitting(
    db: AsyncSession,
    test: Test,
    entry: MockEntry | None,
    attempt_id: int | None = None,
    *,
    modules: dict[int, TestModule] | None = None,
) -> Sitting:
    """Lock the sitting's attempt and read its clock (lock order: test, attempt, entry).

    `test` is the attempt's paper with its modules loaded, and stands in for
    `attempt.test`: re-reading the paper here would drop the questions of the modules
    a caller passes in `modules`, to load the paper once for many sittings.
    `attempt_id` defaults to the entry's.
    """
    if attempt_id is None:
        assert entry is not None and entry.attempt_id is not None
        attempt_id = entry.attempt_id
    attempt = (
        await db.execute(
            select(TestAttempt)
            .where(TestAttempt.id == attempt_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert attempt.test_id == test.id
    if entry is not None:
        # Extra time is given under this lock: read it after the lock, not as the entry
        # stood when the caller loaded it, or a module opened now misses its share
        await db.refresh(entry, attribute_names=["extension_minutes"])
    # Marking and the finish read the paper's modules through `attempt.test`
    set_committed_value(attempt, "test", test)
    if modules is None:
        modules = {m.id: m for m in await paper_import.load_modules(db, test.id)}
    rows = await attempt_flow.module_results(db, attempt.id)
    route = DbRoute(db, test, attempt, modules, rows)
    clock = clock_of(test, entry, attempt, route)
    return Sitting(test, entry, attempt, modules, rows, clock, route)


def _last_step(rows: list[ModuleResult], started_at: datetime) -> datetime:
    """When the sitting last moved: its last hand-in, or its start."""
    return max((utc(r.completed_at) for r in rows if r.completed_at), default=started_at)


def clock_of(test: Test, entry: MockEntry | None, attempt: TestAttempt, route: DbRoute) -> Clock:
    """The clock as the attempt row stores it.

    A finished attempt is a finished clock, which nothing walks. A fresh attempt, with no
    deadline, no break and nothing marked, is a clock not started yet. A legacy row
    missing a field gets it back from its last hand-in.
    """
    clock = Clock(
        paper_minutes=sitting.paper_minutes(test.modules, paper_import.effective_break(test)),
        extension_minutes=entry.extension_minutes if entry is not None else 0,
    )
    if attempt.status != AttemptStatus.IN_PROGRESS:
        clock.started_at = utc(attempt.started_at)
        clock.deadline_at = utc_or_none(attempt.deadline_at)
        clock.finished_at = utc_or_none(attempt.completed_at) or clock.started_at
        clock.auto_submitted = attempt.is_auto_submitted
        return clock
    if (
        attempt.deadline_at is None
        and attempt.module_deadline_at is None
        and attempt.on_break_until is None
        and not route.rows
    ):
        return clock

    started_at = utc(attempt.started_at)
    clock.started_at = started_at
    clock.deadline_at = utc_or_none(attempt.deadline_at) or started_at + timedelta(
        minutes=clock.paper_minutes + clock.extension_minutes
    )
    clock.on_break_until = utc_or_none(attempt.on_break_until)
    if clock.on_break_until is not None:
        return clock

    module_id = attempt.current_module_id
    if module_id is None:
        # In progress with neither a module nor a break: open the next module where the
        # sitting last moved, or finish there when the route is done
        at = _last_step(route.rows, started_at)
        module_id = route.next_module()
        if module_id is None:
            clock.finished_at = at
            clock.auto_submitted = True
            clock.events.append(("auto_submitted", at))
            return clock
        clock.events.append(("module_started", at))
        clock.module_deadline_at = at + module_length(clock, route.minutes(module_id))
    else:
        clock.module_deadline_at = utc_or_none(attempt.module_deadline_at)
        if clock.module_deadline_at is None:
            at = _last_step(route.rows, started_at)
            clock.module_deadline_at = at + module_length(clock, route.minutes(module_id))
    clock.module_id = module_id
    clock.module_started_at = clock.module_deadline_at - module_length(
        clock, route.minutes(module_id)
    )
    return clock


async def write_back(
    db: AsyncSession,
    s: Sitting,
    *,
    actor_id: int | None = None,
    note: str | None = None,
    count: bool = True,
) -> None:
    """Store what the clock did since it was read: its fields, its steps in the entry's
    log (each by `actor_id`, at its own time), and the finish, which hands the entry in.
    `note` goes on the finish. `count=False` leaves the marked questions' counters to
    `count_walked`."""
    attempt, clock, route = s.attempt, s.clock, s.route
    if clock.started_at is not None and attempt.status == AttemptStatus.IN_PROGRESS:
        attempt.current_module_id = clock.module_id
        attempt.module_deadline_at = clock.module_deadline_at
        attempt.on_break_until = clock.on_break_until
        attempt.deadline_at = clock.deadline_at
        if s.entry is not None:
            for name, at in clock.events:
                kind = _LOGGED.get(name)
                if kind is not None:
                    log(db, s.entry.id, kind, actor_id, at=at)
        if clock.finished:
            assert clock.finished_at is not None
            attempt_flow.finish_attempt(attempt, route.rows, route.tallies, clock.finished_at)
            attempt.is_auto_submitted = clock.auto_submitted
            await AnalyticsService(db).record_score_history(attempt)
            if s.entry is not None and await move(
                db, s.entry, (MockEntryStatus.IN_PROGRESS,), MockEntryStatus.SUBMITTED
            ):
                kind = (
                    MockEventKind.AUTO_SUBMITTED
                    if clock.auto_submitted
                    else MockEventKind.SUBMITTED
                )
                log(db, s.entry.id, kind, actor_id, note, at=clock.finished_at)
    if count:
        # Every marked module counts its questions, as a hand-in always has
        await count_answers(db, route.answered_ids, route.correct_ids)
        route.answered_ids.clear()
        route.correct_ids.clear()
    clock.events.clear()
    await db.flush()


async def count_walked(db: AsyncSession, sittings: Iterable[Sitting]) -> None:
    """The question counters of sittings written back with `count=False`, each sitting
    once. A walk over many sittings counts last, after its last attempt lock: holding a
    question's row while it waits on the next attempt would deadlock with that
    attempt's student, who holds the attempt and marks the same questions."""
    answered: Counter[int] = Counter()
    correct: Counter[int] = Counter()
    for s in sittings:
        answered.update(set(s.route.answered_ids))
        correct.update(set(s.route.correct_ids))
        s.route.answered_ids.clear()
        s.route.correct_ids.clear()
    await add_counts(db, answered, correct)


def stored_phase(attempt: TestAttempt) -> sitting.Phase:
    """The sitting's phase as its row stands, without a lock or the paper."""
    if attempt.status != AttemptStatus.IN_PROGRESS:
        return "finished"
    if attempt.on_break_until is not None:
        return "break"
    if attempt.deadline_at is None and attempt.module_deadline_at is None:
        return "not_started"
    return "module"


def remaining(
    attempt: TestAttempt | None, entry: MockEntry | None, test: Test, now: datetime
) -> int | None:
    """Seconds left on whichever clock runs now (R17): the module's, the break's, else
    the paper's. None unless the sitting is in progress. Lock-free, for the lobby and
    the queue; the client only displays it."""
    if attempt is None or attempt.status != AttemptStatus.IN_PROGRESS:
        return None
    if entry is not None and entry.status != MockEntryStatus.IN_PROGRESS:
        return None
    end = (
        utc_or_none(attempt.module_deadline_at)
        or utc_or_none(attempt.on_break_until)
        or utc_or_none(attempt.deadline_at)
    )
    if end is None:
        # Not started yet: the whole paper
        minutes = sitting.paper_minutes(test.modules, paper_import.effective_break(test))
        return (minutes + (entry.extension_minutes if entry is not None else 0)) * 60
    return max(0, int((end - now).total_seconds()))


def is_due(attempt: TestAttempt, now: datetime) -> bool:
    """Whether the clock may have something to walk: a cheap look before the lock."""
    if attempt.status != AttemptStatus.IN_PROGRESS:
        return False
    module_deadline = utc_or_none(attempt.module_deadline_at)
    break_end = utc_or_none(attempt.on_break_until)
    deadline = utc_or_none(attempt.deadline_at)
    return (
        deadline is None
        or deadline + GRACE < now
        or (module_deadline is not None and module_deadline + GRACE < now)
        or (break_end is not None and break_end <= now)
        # A module with no deadline, or neither a module nor a break: a legacy row
        or (attempt.current_module_id is not None and module_deadline is None)
        or (attempt.current_module_id is None and break_end is None)
    )
