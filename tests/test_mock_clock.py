"""The sitting clock, break and save merge (mock-test-prompt.md R17, R18, R20, Part H 5-8)."""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app.core import wallclock
from app.models import MockEvent
from app.models.enums import ModuleDifficulty, SATModule, SATSection
from app.models.mock import MockEventKind
from app.services import mock_queue, routing
from app.services.sitting import (
    MAX_STEPS,
    Clock,
    ClockError,
    can_save,
    close_out,
    end_break,
    extend,
    hand_in,
    merge_answers,
    module_length,
    paper_minutes,
    phase,
    remaining_seconds,
    settle,
    start,
)
from tests.conftest import T0
from tests.test_mock_core import Module

RW, MATH = SATSection.READING_WRITING, SATSection.MATH
M1, M2 = SATModule.MODULE_1, SATModule.MODULE_2
STD, EASY, HARD = ModuleDifficulty.STANDARD, ModuleDifficulty.EASIER, ModuleDifficulty.HARDER


def minutes(n: float) -> timedelta:
    return timedelta(minutes=n)


def real_shape() -> list[Module]:
    """RW 32 + 32, a 10-minute break, Math 35 + 35: the digital SAT."""
    return [
        Module(1, RW, M1, STD, 0, time_limit_minutes=32),
        Module(2, RW, M2, EASY, 1, time_limit_minutes=32),
        Module(3, RW, M2, HARD, 2, time_limit_minutes=32),
        Module(4, MATH, M1, STD, 3, time_limit_minutes=35),
        Module(5, MATH, M2, EASY, 4, time_limit_minutes=35),
        Module(6, MATH, M2, HARD, 5, time_limit_minutes=35),
    ]


class FakeRoute:
    """The paper as the clock sees it, routed by the real routing rules."""

    def __init__(
        self, modules: list[Module], tallies: dict[int, tuple[int, int]], break_minutes: int = 10
    ):
        self.modules = modules
        self.by_id = {m.id: m for m in modules}
        self.tallies = tallies
        self.break_minutes = break_minutes
        self.marked: dict[int, tuple[datetime, bool, int]] = {}

    def minutes(self, module_id: int) -> int:
        return self.by_id[module_id].time_limit_minutes

    def section(self, module_id: int) -> SATSection:
        return self.by_id[module_id].section

    def mark(self, module_id: int, at: datetime, auto: bool, seconds: int) -> None:
        assert module_id not in self.marked, "a module is marked once"
        self.marked[module_id] = (at, auto, seconds)

    def is_marked(self, module_id: int) -> bool:
        return module_id in self.marked

    def next_module(self) -> int | None:
        sat = {mid: self.tallies.get(mid, (0, 27)) for mid in self.marked}
        following = routing.next_module(self.modules, sat)
        return following.id if following else None


def unstarted(
    extension: int = 0, tallies=None, modules: list[Module] | None = None, break_minutes: int = 10
) -> tuple[Clock, FakeRoute]:
    modules = modules or real_shape()
    route = FakeRoute(modules, tallies or {1: (20, 27), 4: (5, 22)}, break_minutes)
    length = paper_minutes(modules, route.break_minutes)
    return Clock(paper_minutes=length, extension_minutes=extension), route


def started(extension: int = 0, tallies=None, **paper) -> tuple[Clock, FakeRoute]:
    clock, route = unstarted(extension, tallies, **paper)
    start(clock, route, T0)
    return clock, route


def math_only() -> list[Module]:
    return [m for m in real_shape() if m.section == MATH]


def kinds(clock: Clock) -> list[str]:
    return [kind for kind, _ in clock.events]


class TestClock:
    def test_the_paper_length_is_the_longest_route_plus_the_break(self):
        assert paper_minutes(real_shape(), 10) == 32 + 32 + 10 + 35 + 35
        assert paper_minutes([m for m in real_shape() if m.section == MATH], 10) == 70

    def test_start_opens_module_1_in_the_same_step_and_is_idempotent(self):
        clock, route = started()
        assert clock.module_id == 1
        assert clock.module_deadline_at == T0 + minutes(32)
        assert clock.deadline_at == T0 + minutes(144)
        start(clock, route, T0 + minutes(5))
        assert clock.started_at == T0 and clock.module_id == 1

    def test_a_read_after_40_minutes_marks_module_1_at_its_deadline(self):
        clock, route = started()
        settle(clock, route, T0 + minutes(40))
        assert route.marked[1] == (T0 + minutes(32), True, 32 * 60)
        assert clock.module_id == 3  # earned harder
        assert clock.module_started_at == T0 + minutes(32)
        assert clock.module_deadline_at == T0 + minutes(64)

    def test_a_read_two_hours_later_walks_to_the_end_on_anchored_times(self):
        clock, route = started()
        settle(clock, route, T0 + minutes(40))
        settle(clock, route, T0 + minutes(160))
        assert route.marked[3][0] == T0 + minutes(64)
        assert route.marked[4][0] == T0 + minutes(64 + 10 + 35)  # the break ended at 74
        assert route.marked[5][0] == T0 + minutes(144)  # routed easier
        assert clock.finished_at == T0 + minutes(144)
        assert clock.auto_submitted
        assert ("break_ended", T0 + minutes(74)) in clock.events

    def test_a_refresh_never_adds_time(self):
        clock, route = started()
        now = T0 + minutes(10)
        settle(clock, route, now)
        left = remaining_seconds(clock, now)
        settle(clock, route, now + timedelta(seconds=30))
        assert remaining_seconds(clock, now + timedelta(seconds=30)) == left - 30
        assert clock.module_deadline_at == T0 + minutes(32)

    def test_the_extension_is_shared_pro_rata(self):
        clock, route = started(extension=36)  # a quarter of 144 minutes
        assert clock.module_deadline_at == T0 + minutes(40)
        assert module_length(clock, 35) == minutes(35 * 1.25)
        assert clock.deadline_at == T0 + minutes(180)

    def test_an_early_hand_in_starts_the_next_module_at_once(self):
        clock, route = started()
        assert hand_in(clock, route, T0 + minutes(10), module_id=1)
        assert route.marked[1] == (T0 + minutes(10), False, 600)
        assert clock.module_started_at == T0 + minutes(10)

    def test_a_late_hand_in_inside_the_grace_is_anchored_at_the_deadline(self):
        clock, route = started()
        hand_in(clock, route, T0 + minutes(32) + timedelta(seconds=3), module_id=1)
        assert route.marked[1] == (T0 + minutes(32), False, 32 * 60)

    def test_saves_stop_after_the_deadline_and_its_grace(self):
        clock, _ = started()
        assert can_save(clock, T0 + minutes(32) + timedelta(seconds=5))
        assert not can_save(clock, T0 + minutes(32) + timedelta(seconds=6))


class TestBreak:
    def on_break(self) -> tuple[Clock, FakeRoute, datetime]:
        clock, route = started()
        hand_in(clock, route, T0 + minutes(10), module_id=1)
        at = T0 + minutes(20)
        hand_in(clock, route, at, module_id=3)
        assert clock.on_break_until == at + minutes(10)
        return clock, route, at

    def test_hand_in_and_save_are_refused_during_the_break(self):
        clock, route, at = self.on_break()
        with pytest.raises(ClockError):
            hand_in(clock, route, at + minutes(1), module_id=4)
        assert not can_save(clock, at + minutes(1))
        assert remaining_seconds(clock, at + minutes(1)) == 9 * 60

    def test_a_repeated_hand_in_is_not_an_error(self):
        clock, route, at = self.on_break()
        assert hand_in(clock, route, at + minutes(1), module_id=3) is False

    def test_end_break_opens_the_next_module_now_and_is_idempotent(self):
        clock, route, at = self.on_break()
        now = at + minutes(3)
        end_break(clock, route, now)
        assert clock.module_id == 4 and clock.module_started_at == now
        end_break(clock, route, now + minutes(1))
        assert clock.module_id == 4 and clock.module_started_at == now

    def test_without_end_break_the_module_opens_at_the_break_end(self):
        clock, route, at = self.on_break()
        settle(clock, route, at + minutes(10) + timedelta(seconds=1))
        assert clock.module_id == 4
        assert clock.module_started_at == at + minutes(10)


class TestSaveMerge:
    def test_a_save_writes_only_the_current_module(self):
        sheet = {"1": "A", "2": "B"}
        incoming = {"1": "C", "40": "12", "41": "7"}
        merged = merge_answers(sheet, incoming, current_question_ids=[40, 41])
        assert merged == {"1": "A", "2": "B", "40": "12", "41": "7"}
        assert sheet == {"1": "A", "2": "B"}

    def test_a_save_replaces_the_current_module_so_a_cleared_answer_is_cleared(self):
        sheet = {"1": "A", "40": "12", "41": "7"}
        merged = merge_answers(sheet, {"40": "13"}, current_question_ids=[40, 41])
        assert merged == {"1": "A", "40": "13"}
        assert sheet == {"1": "A", "40": "12", "41": "7"}

    def test_an_empty_answer_is_no_answer(self):
        merged = merge_answers({"40": "12"}, {"40": "", "41": "7"}, current_question_ids=[40, 41])
        assert merged == {"41": "7"}

    def test_only_text_is_kept(self):
        incoming: dict = {"40": None, "41": 7, "42": "B"}
        assert merge_answers(None, incoming, current_question_ids=[40, 41, 42]) == {"42": "B"}

    def test_it_is_always_a_new_dict(self):
        sheet = {"1": "A"}
        merged = merge_answers(sheet, {}, current_question_ids=[])
        assert merged == sheet and merged is not sheet
        assert merge_answers(None, {}, current_question_ids=[40]) == {}


class TestExtend:
    def test_before_the_start_it_lengthens_every_module(self):
        clock, route = unstarted()
        extend(clock, route, 36)  # a quarter of 144 minutes
        assert clock.deadline_at is None
        start(clock, route, T0)
        assert clock.module_deadline_at == T0 + minutes(40)
        assert clock.deadline_at == T0 + minutes(180)

    def test_mid_module_it_moves_the_module_by_its_share_and_the_paper_by_all_of_it(self):
        clock, route = started()
        settle(clock, route, T0 + minutes(10))
        extend(clock, route, 36)
        assert clock.module_deadline_at == T0 + minutes(32 + 8)
        assert clock.deadline_at == T0 + minutes(144 + 36)
        assert clock.module_started_at == T0
        # The next module opens with its own share
        settle(clock, route, T0 + minutes(41))
        assert clock.module_id == 3
        assert clock.module_deadline_at == T0 + minutes(40 + 40)

    def test_the_deadline_less_the_length_is_still_the_modules_start(self):
        clock, route = started()
        for extra in (5, 13, 1):
            extend(clock, route, extra)
            assert clock.module_deadline_at is not None
            assert clock.module_deadline_at - module_length(clock, 32) == T0

    def test_on_the_break_the_break_keeps_its_end(self):
        clock, route = started()
        hand_in(clock, route, T0 + minutes(10), module_id=1)
        hand_in(clock, route, T0 + minutes(20), module_id=3)
        extend(clock, route, 36)
        assert clock.on_break_until == T0 + minutes(30)
        assert clock.deadline_at == T0 + minutes(180)
        settle(clock, route, T0 + minutes(31))
        assert clock.module_id == 4
        assert clock.module_deadline_at == T0 + minutes(30 + 35 * 1.25)

    def test_after_the_finish_only_the_minutes_are_counted(self):
        clock, route = started()
        settle(clock, route, T0 + minutes(200))
        deadline = clock.deadline_at
        extend(clock, route, 10)
        assert clock.extension_minutes == 10
        assert clock.deadline_at == deadline
        assert clock.module_deadline_at is None


class TestCloseOut:
    def test_the_open_module_is_marked_even_with_nothing_answered(self):
        clock, route = started()
        close_out(clock, route, T0 + minutes(10))
        assert route.marked == {1: (T0 + minutes(10), True, 600)}
        assert clock.finished_at == T0 + minutes(10)
        assert clock.auto_submitted
        assert kinds(clock)[-2:] == ["module_submitted", "auto_submitted"]

    def test_inside_the_grace_the_module_is_marked_at_its_deadline(self):
        clock, route = started()
        close_out(clock, route, T0 + minutes(32) + timedelta(seconds=3))
        assert route.marked[1] == (T0 + minutes(32), True, 32 * 60)
        assert clock.finished_at == T0 + minutes(32)
        assert 3 not in route.marked

    def test_a_missed_deadline_is_walked_first(self):
        clock, route = started()
        close_out(clock, route, T0 + minutes(40))
        assert route.marked[1] == (T0 + minutes(32), True, 32 * 60)
        assert route.marked[3] == (T0 + minutes(40), True, 8 * 60)
        assert clock.finished_at == T0 + minutes(40)

    def test_on_the_break_it_finishes_at_now_with_nothing_marked(self):
        clock, route = started()
        hand_in(clock, route, T0 + minutes(10), module_id=1)
        hand_in(clock, route, T0 + minutes(20), module_id=3)
        close_out(clock, route, T0 + minutes(25))
        assert list(route.marked) == [1, 3]
        assert clock.finished_at == T0 + minutes(25)
        assert clock.auto_submitted and clock.on_break_until is None

    def test_a_break_that_ended_opens_its_module_before_the_close(self):
        clock, route = started()
        hand_in(clock, route, T0 + minutes(10), module_id=1)
        hand_in(clock, route, T0 + minutes(20), module_id=3)
        close_out(clock, route, T0 + minutes(31))
        assert route.marked[4] == (T0 + minutes(31), True, 60)

    def test_it_does_nothing_before_the_start_or_after_the_finish(self):
        clock, route = unstarted()
        close_out(clock, route, T0)
        assert clock.started_at is None and not clock.finished and not route.marked
        clock, route = started()
        hand_in(clock, route, T0 + minutes(10), module_id=1)
        close_out(clock, route, T0 + minutes(20))
        events = list(clock.events)
        close_out(clock, route, T0 + minutes(30))
        assert clock.finished_at == T0 + minutes(20)
        assert clock.events == events


class TestPhase:
    def test_the_phases_of_a_sitting(self):
        clock, route = unstarted()
        assert phase(clock) == "not_started"
        start(clock, route, T0)
        assert phase(clock) == "module"
        hand_in(clock, route, T0 + minutes(10), module_id=1)
        hand_in(clock, route, T0 + minutes(20), module_id=3)
        assert phase(clock) == "break"
        end_break(clock, route, T0 + minutes(21))
        assert phase(clock) == "module"
        settle(clock, route, T0 + minutes(200))
        assert phase(clock) == "finished"


class ChainRoute:
    """One-minute modules one after another in one section, so a long absence needs
    more steps than one settle takes."""

    break_minutes = 0

    def __init__(self, count: int):
        self.count = count
        self.marked: list[int] = []

    def minutes(self, module_id: int) -> int:
        return 1

    def section(self, module_id: int) -> SATSection:
        return RW

    def mark(self, module_id: int, at: datetime, auto: bool, seconds: int) -> None:
        self.marked.append(module_id)

    def is_marked(self, module_id: int) -> bool:
        return module_id in self.marked

    def next_module(self) -> int | None:
        return len(self.marked) + 1 if len(self.marked) < self.count else None


class TestStepCap:
    def test_one_settle_takes_at_most_16_steps_and_the_next_carries_on(self):
        route = ChainRoute(20)
        clock = Clock(paper_minutes=20)
        start(clock, route, T0)
        settle(clock, route, T0 + timedelta(days=1))
        assert len(route.marked) == MAX_STEPS == 16
        assert not clock.finished
        assert clock.module_id == 17 and clock.module_started_at == T0 + minutes(16)
        settle(clock, route, T0 + timedelta(days=1))
        assert route.marked == list(range(1, 21))
        assert clock.finished_at == T0 + minutes(20)


class TestOneSection:
    def test_a_one_section_paper_has_no_break(self):
        assert paper_minutes(math_only(), 10) == 70
        clock, route = started(modules=math_only())
        assert clock.module_id == 4 and clock.deadline_at == T0 + minutes(70)
        hand_in(clock, route, T0 + minutes(10), module_id=4)
        assert clock.on_break_until is None
        assert clock.module_id == 5 and clock.module_started_at == T0 + minutes(10)

    def test_a_long_absence_walks_it_to_the_end_without_a_break(self):
        clock, route = started(modules=math_only())
        settle(clock, route, T0 + minutes(120))
        assert route.marked[4][0] == T0 + minutes(35)
        assert route.marked[5][0] == T0 + minutes(70)
        assert clock.finished_at == T0 + minutes(70) and clock.auto_submitted
        assert "break_started" not in kinds(clock)

    def test_two_sections_with_no_break_minutes_run_straight_on(self):
        clock, route = started(break_minutes=0)
        assert clock.deadline_at == T0 + minutes(134)
        settle(clock, route, T0 + minutes(65))
        assert clock.module_id == 4 and clock.module_started_at == T0 + minutes(64)
        assert "break_started" not in kinds(clock)


class TestTimeSeam:
    def test_the_frozen_clock_moves_only_when_told(self, frozen):
        assert wallclock.now() == T0
        assert frozen.advance(minutes=40) == T0 + minutes(40)
        assert wallclock.now() == T0 + minutes(40)
        frozen.set(T0 + minutes(2))
        assert wallclock.now() == T0 + minutes(2)

    def test_an_event_is_logged_at_its_own_time_or_now(self, frozen):
        added: list[MockEvent] = []
        db = SimpleNamespace(add=added.append)
        mock_queue._log(db, 1, MockEventKind.MODULE_SUBMITTED, at=T0 - minutes(8))  # type: ignore[arg-type]
        mock_queue._log(db, 1, MockEventKind.FULLSCREEN_EXIT)  # type: ignore[arg-type]
        assert [e.created_at for e in added] == [T0 - minutes(8), T0]


class TestDuplicateHandIn:
    def test_two_hand_ins_mark_the_module_once(self):
        clock, route = started()
        now = T0 + minutes(32)
        assert hand_in(clock, route, now, module_id=1) is True
        assert hand_in(clock, route, now, module_id=1) is False
        assert list(route.marked) == [1]
