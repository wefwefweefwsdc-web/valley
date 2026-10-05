"""The sitting clock (mock-test-prompt.md R17, R18): the server is the only authority.

There is no background worker. Every read and write first calls `settle`, which walks
the sitting forward through anything that should already have happened: a module
whose deadline has passed is marked at its deadline, a break whose end has passed
opens the next module at the break's end. Each step is anchored to the previous
event's time, never to the time of the read, so a laptop closed through two deadlines
is walked forward correctly and a refresh can never buy time.

This module is pure: `Clock` holds the sitting's clock fields and a `Route` supplies
the paper (module lengths, marking, which module is next). The endpoints wire it to
the database.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal, Protocol

from app.models.enums import SATModule, SATSection

GRACE = timedelta(seconds=5)
MAX_STEPS = 16

Phase = Literal["not_started", "module", "break", "finished"]


class ClockError(Exception):
    """A request the clock refuses (the endpoints answer 409)."""


class Route(Protocol):
    break_minutes: int

    def minutes(self, module_id: int) -> int: ...

    def section(self, module_id: int) -> SATSection: ...

    def mark(self, module_id: int, at: datetime, auto: bool, seconds: int) -> None:
        """Mark the module from the saved answers, as of `at`."""

    def is_marked(self, module_id: int) -> bool: ...

    def next_module(self) -> int | None:
        """The module to sit next, derived from the modules marked so far."""


class TimedModule(Protocol):
    section: SATSection
    module: SATModule
    time_limit_minutes: int


@dataclass
class Clock:
    paper_minutes: int
    extension_minutes: int = 0
    started_at: datetime | None = None
    deadline_at: datetime | None = None
    module_id: int | None = None
    module_started_at: datetime | None = None
    module_deadline_at: datetime | None = None
    on_break_until: datetime | None = None
    finished_at: datetime | None = None
    auto_submitted: bool = False
    events: list[tuple[str, datetime]] = field(default_factory=list)

    @property
    def finished(self) -> bool:
        return self.finished_at is not None


def paper_minutes(modules: Iterable[TimedModule], break_minutes: int) -> int:
    """A modular paper's length: per section, the longest Module 1 plus the longest
    Module 2, plus the break when there are two sections."""
    longest: dict[tuple[SATSection, SATModule], int] = {}
    for m in modules:
        key = (m.section, m.module)
        longest[key] = max(longest.get(key, 0), m.time_limit_minutes)
    sections = {section for section, _ in longest}
    return sum(longest.values()) + (break_minutes if len(sections) > 1 else 0)


def module_length(clock: Clock, minutes: int) -> timedelta:
    """A module's minutes plus its pro-rata share of the extension."""
    share = clock.extension_minutes * minutes / clock.paper_minutes if clock.paper_minutes else 0
    return timedelta(minutes=minutes + share)


def _open(clock: Clock, route: Route, module_id: int, at: datetime) -> None:
    clock.module_id = module_id
    clock.module_started_at = at
    clock.module_deadline_at = at + module_length(clock, route.minutes(module_id))
    clock.on_break_until = None
    clock.events.append(("module_started", at))


def _finish(clock: Clock, at: datetime, auto: bool) -> None:
    clock.module_id = None
    clock.module_started_at = None
    clock.module_deadline_at = None
    clock.on_break_until = None
    clock.finished_at = at
    clock.auto_submitted = auto
    clock.events.append(("auto_submitted" if auto else "submitted", at))


def _mark(clock: Clock, route: Route, at: datetime, auto: bool) -> SATSection:
    """Mark the open module as of `at` and close it; returns its section."""
    module_id = clock.module_id
    assert module_id is not None and clock.module_started_at is not None
    length = module_length(clock, route.minutes(module_id)).total_seconds()
    seconds = int(min(max((at - clock.module_started_at).total_seconds(), 0), length))
    route.mark(module_id, at, auto, seconds)
    clock.events.append(("module_submitted", at))
    clock.module_id = None
    clock.module_started_at = None
    clock.module_deadline_at = None
    return route.section(module_id)


def _close_module(clock: Clock, route: Route, at: datetime, auto: bool) -> None:
    """Mark the open module, then open the next one, start the break, or finish."""
    section = _mark(clock, route, at, auto)
    following = route.next_module()
    if following is None:
        _finish(clock, at, auto)
    elif route.section(following) != section and route.break_minutes > 0:
        clock.on_break_until = at + timedelta(minutes=route.break_minutes)
        clock.events.append(("break_started", at))
    else:
        _open(clock, route, following, at)


def start(clock: Clock, route: Route, now: datetime) -> None:
    """Start the paper and open its first module together. Idempotent."""
    if clock.started_at is not None:
        return
    clock.started_at = now
    clock.deadline_at = now + timedelta(minutes=clock.paper_minutes + clock.extension_minutes)
    clock.events.append(("started", now))
    first = route.next_module()
    if first is None:
        _finish(clock, now, auto=False)
    else:
        _open(clock, route, first, now)


def settle(clock: Clock, route: Route, now: datetime) -> None:
    """Walk the sitting forward to `now`, each step at the time it should have happened."""
    for _ in range(MAX_STEPS):
        if clock.started_at is None or clock.finished:
            return
        if clock.on_break_until is not None and now >= clock.on_break_until:
            following = route.next_module()
            clock.events.append(("break_ended", clock.on_break_until))
            if following is None:
                _finish(clock, clock.on_break_until, auto=True)
            else:
                _open(clock, route, following, clock.on_break_until)
            continue
        if clock.module_deadline_at is not None and now > clock.module_deadline_at + GRACE:
            _close_module(clock, route, clock.module_deadline_at, auto=True)
            continue
        assert clock.deadline_at is not None
        if now > clock.deadline_at + GRACE:
            if clock.module_id is not None:
                _mark(clock, route, clock.deadline_at, auto=True)
            _finish(clock, clock.deadline_at, auto=True)
            continue
        return


def hand_in(clock: Clock, route: Route, now: datetime, module_id: int) -> bool:
    """Hand in the current module. Early: at now. Late: at its deadline.

    Returns False when `module_id` was already handed in (a duplicate), so the caller
    answers with the current state instead of an error.
    """
    settle(clock, route, now)
    if clock.module_id != module_id:
        if route.is_marked(module_id):
            return False
        # Includes the break, when no module is open
        raise ClockError("That module is not open.")
    assert clock.module_deadline_at is not None
    _close_module(clock, route, min(now, clock.module_deadline_at), auto=False)
    return True


def end_break(clock: Clock, route: Route, now: datetime) -> None:
    """Resume early: open the next module at now. It can only shorten the break. Idempotent."""
    settle(clock, route, now)
    if clock.on_break_until is None or clock.finished:
        return
    following = route.next_module()
    clock.events.append(("break_ended", now))
    if following is None:
        _finish(clock, now, auto=False)
    else:
        _open(clock, route, following, now)


def extend(clock: Clock, route: Route, minutes: int) -> None:
    """Extra time (R20). The paper's deadline moves by all of it and the open module's
    by its pro-rata share. A break keeps its end; a module not yet open gets its share
    when it opens, through `module_length`."""
    open_minutes = route.minutes(clock.module_id) if clock.module_id is not None else 0
    before = module_length(clock, open_minutes)
    clock.extension_minutes += minutes
    if clock.started_at is None or clock.finished:
        return
    if clock.deadline_at is not None:
        clock.deadline_at += timedelta(minutes=minutes)
    if clock.module_id is not None and clock.module_deadline_at is not None:
        # The share as the change in the module's length, so the deadline minus the
        # length is still exactly when the module opened
        clock.module_deadline_at += module_length(clock, open_minutes) - before


def close_out(clock: Clock, route: Route, now: datetime) -> None:
    """The mock closed (R20): walk the sitting to now, mark the open module as it stands,
    even with nothing answered, and finish. Modules not reached get no result."""
    settle(clock, route, now)
    if clock.started_at is None or clock.finished:
        return
    if clock.module_id is not None:
        assert clock.module_deadline_at is not None
        at = min(now, clock.module_deadline_at)
        _mark(clock, route, at, auto=True)
    else:
        # On the break: nothing is open to mark
        assert clock.deadline_at is not None
        at = min(now, clock.deadline_at)
    _finish(clock, at, auto=True)


def phase(clock: Clock) -> Phase:
    """Where the sitting stands, as the paper page shows it."""
    if clock.started_at is None:
        return "not_started"
    if clock.finished:
        return "finished"
    if clock.on_break_until is not None:
        return "break"
    return "module"


def can_save(clock: Clock, now: datetime) -> bool:
    """Saves are refused during the break and after the current deadline + grace."""
    return (
        not clock.finished
        and clock.module_id is not None
        and clock.module_deadline_at is not None
        and now <= clock.module_deadline_at + GRACE
    )


def merge_answers(
    sheet: Mapping[str, str] | None,
    incoming: Mapping[str, str],
    current_question_ids: Iterable[int],
) -> dict[str, str]:
    """A save replaces the current module's answers and leaves every other answer alone.

    The client sends its whole module, so an answer it cleared is cleared here too; an
    empty string is no answer. Always a new dict, so the JSON column sees the change.
    """
    allowed = {str(q) for q in current_question_ids}
    merged = {key: value for key, value in (sheet or {}).items() if str(key) not in allowed}
    for key, value in incoming.items():
        if str(key) in allowed and isinstance(value, str) and value != "":
            merged[str(key)] = value
    return merged


def remaining_seconds(clock: Clock, now: datetime) -> int:
    """Seconds left on whichever clock is running now; the client only displays it."""
    if clock.finished:
        return 0
    if clock.module_deadline_at is not None:
        end = clock.module_deadline_at
    elif clock.on_break_until is not None:
        end = clock.on_break_until
    elif clock.deadline_at is not None:
        end = clock.deadline_at
    else:
        return int((clock.paper_minutes + clock.extension_minutes) * 60)
    return max(0, int((end - now).total_seconds()))
