"""Marking, routing, scaled scores and ranking (mock-test-prompt.md R23-R26, Part H 1-4, 10)."""

from dataclasses import dataclass

import pytest

from app.models.enums import ModuleDifficulty, SATModule, SATSection
from app.services.marking import is_answered, is_correct, is_scorable, normalise
from app.services.results import competition_rank, modular_performance
from app.services.routing import earned_difficulty, next_module, pick_module_2
from app.services.scoring import (
    FULL_BAND,
    mock_total,
    practice_total,
    scale,
    section_band,
    section_score,
)

RW, MATH = SATSection.READING_WRITING, SATSection.MATH
M1, M2 = SATModule.MODULE_1, SATModule.MODULE_2
STD, EASY, HARD = ModuleDifficulty.STANDARD, ModuleDifficulty.EASIER, ModuleDifficulty.HARDER


@dataclass
class Module:
    id: int
    section: SATSection
    module: SATModule
    difficulty: ModuleDifficulty = STD
    order_index: int = 0
    scale_min: int | None = None
    scale_max: int | None = None
    time_limit_minutes: int = 32


def section_of(
    *specs: tuple[SATModule, ModuleDifficulty], section: SATSection = RW, first_id: int = 1
):
    return [
        Module(id=first_id + i, section=section, module=mod, difficulty=diff, order_index=i)
        for i, (mod, diff) in enumerate(specs)
    ]


class TestNormaliser:
    @pytest.mark.parametrize(
        ("given", "key"),
        [("0.50", "0.5"), (".5", "0.5"), ("+0.5", "0.5"), ("4.0", "4"), ("-.5", "-0.5"),
         ("b", "B"), ("1 / 2", "1/2")],
    )
    def test_these_match(self, given, key):
        assert normalise(given) == normalise(key)
        assert is_correct(given, [key])

    @pytest.mark.parametrize(
        ("given", "key"), [("1/2", "0.5"), ("50%", "0.5"), ("10", "100"), ("1.5", "15")]
    )
    def test_these_do_not(self, given, key):
        assert not is_correct(given, [key])

    @pytest.mark.parametrize("zero", ["0", "-0", "0.0", "-0.0", ".0", "-.0", "+0", "0."])
    def test_every_spelling_of_zero_is_zero(self, zero):
        assert normalise(zero) == "0"

    def test_any_listed_form_is_accepted(self):
        assert is_correct("0.5", ["1/2", ".5"])
        assert is_correct("1/2", ["1/2", ".5"])


class TestKeylessQuestion:
    @pytest.mark.parametrize("key", [None, [], [""], ["  "], ""])
    def test_an_empty_key_is_unscorable(self, key):
        assert not is_scorable(key)
        assert not is_correct("", key)
        assert not is_correct("A", key)

    def test_a_blank_answer_is_neither_answered_nor_correct(self):
        assert not is_answered("   ")
        assert not is_answered(None)
        assert not is_correct(" ", ["A"])
        assert is_answered(" a ")


class TestRouting:
    def test_real_shape_cuts_at_055(self):
        both = [EASY, HARD]
        assert earned_difficulty(15, 27, both) == HARD  # 0.556
        assert earned_difficulty(14, 27, both) == EASY  # 0.519
        assert earned_difficulty(11, 20, both) == HARD  # exactly 0.55

    def test_a_paper_with_a_standard_module_cuts_at_070_and_040(self):
        all_three = [EASY, STD, HARD]
        assert earned_difficulty(7, 10, all_three) == HARD
        assert earned_difficulty(4, 10, all_three) == EASY
        assert earned_difficulty(11, 20, all_three) == STD

    def test_nothing_scorable_counts_as_nothing_right(self):
        assert earned_difficulty(0, 0, [EASY, HARD]) == EASY

    def test_a_missing_module_falls_back_to_the_nearest(self):
        std_easy = section_of((M2, STD), (M2, EASY))
        assert pick_module_2(std_easy, HARD).difficulty == STD
        assert pick_module_2([m for m in std_easy if m.difficulty == EASY], HARD).difficulty == EASY
        std_hard = section_of((M2, STD), (M2, HARD))
        assert pick_module_2(std_hard, EASY).difficulty == STD
        assert pick_module_2([m for m in std_hard if m.difficulty == HARD], EASY).difficulty == HARD

    def test_the_route_is_walked_section_by_section(self):
        rw = section_of((M1, STD), (M2, EASY), (M2, HARD))
        math = section_of((M1, STD), (M2, EASY), (M2, HARD), section=MATH, first_id=10)
        paper = rw + math
        assert next_module(paper, {}).id == 1
        assert next_module(paper, {1: (20, 27)}).id == 3  # earned harder
        assert next_module(paper, {1: (20, 27), 3: (1, 27)}).id == 10
        assert next_module(paper, {1: (20, 27), 3: (1, 27), 10: (2, 22)}).id == 11  # easier
        assert next_module(paper, {1: (20, 27), 3: (1, 27), 10: (2, 22), 11: (0, 22)}) is None

    def test_a_section_without_module_2_ends_after_module_1(self):
        paper = section_of((M1, STD)) + section_of((M1, STD), section=MATH, first_id=10)
        assert next_module(paper, {1: (1, 4)}).id == 10

    def test_a_lone_module_2_is_sat_by_everyone(self):
        paper = section_of((M2, HARD))
        assert next_module(paper, {}).id == 1
        assert next_module(paper, {1: (0, 4)}) is None

    def test_several_module_2s_and_no_module_1_are_skipped(self):
        assert next_module(section_of((M2, EASY), (M2, HARD)), {}) is None

    def test_the_scope_limits_the_sections(self):
        paper = section_of((M1, STD)) + section_of((M1, STD), section=MATH, first_id=10)
        assert next_module(paper, {}, sections=[MATH]).id == 10
        assert next_module(paper, {1: (1, 4)}, sections=[RW]) is None


class TestScaledScores:
    """The worked examples in R25, four questions per module."""

    def test_module_1_only(self):
        paper = section_of((M1, STD))
        assert section_score(paper, RW, {1: (4, 4)}, default_bands=True) == 800
        assert section_score(paper, RW, {1: (0, 4)}, default_bands=True) == 200
        assert mock_total([800, None]) == 800

    def test_a_lone_standard_module_2(self):
        paper = section_of((M1, STD), (M2, STD))
        assert section_score(paper, RW, {1: (4, 4), 2: (4, 4)}, default_bands=True) == 700
        assert section_score(paper, RW, {1: (0, 4), 2: (0, 4)}, default_bands=True) == 300

    def test_earned_harder_but_sat_standard_scores_on_the_harder_band(self):
        paper = section_of((M1, STD), (M2, STD), (M2, EASY))
        assert next_module(paper, {1: (4, 4)}).id == 2  # no harder module: standard
        assert section_score(paper, RW, {1: (4, 4), 2: (2, 4)}, default_bands=True) == 690

    def test_two_of_eight_on_the_easier_band(self):
        paper = section_of((M1, STD), (M2, STD), (M2, EASY))
        assert next_module(paper, {1: (1, 4)}).id == 3
        assert section_score(paper, RW, {1: (1, 4), 3: (1, 4)}, default_bands=True) == 310

    def test_never_reaching_module_2_uses_the_band_routed_to(self):
        paper = section_of((M1, STD), (M2, EASY), (M2, HARD))
        assert section_band(paper[0], paper[1:], {1: (4, 4)}, default_bands=True) == (350, 800)
        assert section_band(paper[0], paper[1:], {1: (0, 4)}, default_bands=True) == (200, 650)

    def test_a_single_non_standard_module_2_uses_the_full_band(self):
        paper = section_of((M1, STD), (M2, EASY))
        band = section_band(paper[0], paper[1:], {1: (4, 4), 2: (4, 4)}, default_bands=True)
        assert band == FULL_BAND

    def test_earned_easier_but_sat_standard_mirrors_the_harder_band(self):
        paper = section_of((M1, STD), (M2, STD), (M2, HARD))
        band = section_band(paper[0], paper[1:], {1: (0, 4), 2: (0, 4)}, default_bands=True)
        assert band == (200, 650)

    def test_no_module_1_uses_the_band_of_the_one_module_2(self):
        paper = section_of((M2, STD))
        assert section_score(paper, RW, {1: (4, 4)}, default_bands=True) == 700

    def test_a_module_band_can_be_overridden(self):
        paper = section_of((M1, STD), (M2, STD))
        paper[1].scale_min, paper[1].scale_max = (400, 760)
        assert section_score(paper, RW, {1: (4, 4), 2: (4, 4)}, default_bands=True) == 760

    def test_a_section_not_sat_has_no_score(self):
        paper = section_of((M1, STD)) + section_of((M1, STD), section=MATH, first_id=10)
        assert section_score(paper, MATH, {1: (4, 4)}, default_bands=True) is None

    def test_practice_tests_keep_the_full_band(self):
        paper = section_of((M1, STD), (M2, STD))
        assert section_score(paper, RW, {1: (4, 4), 2: (4, 4)}, default_bands=False) == 800
        assert practice_total(200, None) == 400
        assert practice_total(None, None) is None
        assert practice_total(500, 600) == 1100

    def test_halves_round_to_even(self):
        assert scale(1, 8, FULL_BAND) == 280  # 27.5 -> 28
        assert scale(3, 8, FULL_BAND) == 420  # 42.5 -> 42

    def test_the_legacy_formula_gives_the_same_numbers(self):
        def legacy(correct: int, total: int) -> int:
            scaled = 800 - (total - correct) * (600 / total)
            return max(200, min(800, round(scaled / 10) * 10))

        for total in range(1, 60):
            for correct in range(total + 1):
                assert scale(correct, total, FULL_BAND) == legacy(correct, total), (correct, total)


@dataclass
class Row:
    name: str
    submitted: bool
    total: int | None = None
    correct: int = 0
    time: int = 0


class TestRanking:
    def test_ties_share_a_rank_and_no_shows_are_not_ranked(self):
        rows = [
            Row("no-show", submitted=False),
            Row("b", True, 1400, 50, 7000),
            Row("a", True, 1500, 60, 7000),
            Row("c", True, 1400, 50, 7000),
            Row("writing", submitted=False, total=None),
            Row("d", True, 1300, 40, 6000),
        ]
        table = competition_rank(
            rows,
            lambda r: modular_performance(r.total, r.correct, r.time) if r.submitted else None,
            tiebreak=lambda r: (r.name,),
        )
        assert [(r.name, rank) for r, rank in table] == [
            ("a", 1), ("b", 2), ("c", 2), ("d", 4), ("no-show", None), ("writing", None),
        ]

    def test_time_breaks_a_tie_in_score(self):
        rows = [Row("slow", True, 1400, 50, 8000), Row("fast", True, 1400, 50, 7000)]
        table = competition_rank(rows, lambda r: modular_performance(r.total, r.correct, r.time))
        assert [(r.name, rank) for r, rank in table] == [("fast", 1), ("slow", 2)]
