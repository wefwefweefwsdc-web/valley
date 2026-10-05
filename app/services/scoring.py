"""Scaled section scores (mock-test-prompt.md R25).

Per section, over the modules the student sat:

    share = Σ correct / Σ scorable      (0 when nothing is scorable)
    score = clamp(round((low + (high − low) × share) / 10) × 10, low, high)

`round` is Python's, which rounds halves to even, and the share is an exact fraction,
so the same answers always give the same score.

A mock sitting uses the default Module 2 bands below. A practice test scores every
module on the full 200-800 band, which is the formula it has always used, unless a
module carries its own `scale_min`/`scale_max`.
"""

from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Protocol

from app.models.enums import ModuleDifficulty, SATModule, SATSection
from app.services.routing import (
    COMPLETE_ROUTES,
    earned_difficulty,
    pick_module_2,
    share,
    split_section,
)

Band = tuple[int, int]

FULL_BAND: Band = (200, 800)
DEFAULT_BANDS: dict[ModuleDifficulty, Band] = {
    ModuleDifficulty.HARDER: (350, 800),
    ModuleDifficulty.STANDARD: (300, 700),
    ModuleDifficulty.EASIER: (200, 650),
}

_OPPOSITE = {
    ModuleDifficulty.HARDER: ModuleDifficulty.EASIER,
    ModuleDifficulty.EASIER: ModuleDifficulty.HARDER,
}


class ScoredModule(Protocol):
    id: int
    section: SATSection
    module: SATModule
    difficulty: ModuleDifficulty
    order_index: int
    scale_min: int | None
    scale_max: int | None


# module id -> (correct, scorable) for each module the student sat
Tallies = Mapping[int, tuple[int, int]]


def scale(correct: int, scorable: int, band: Band) -> int:
    low, high = band
    point = (low + (high - low) * share(correct, scorable)) / 10
    return max(low, min(high, round(point) * 10))


def module_band(module: ScoredModule, default_bands: bool) -> Band:
    if module.scale_min is not None and module.scale_max is not None:
        return (module.scale_min, module.scale_max)
    if default_bands and module.module == SATModule.MODULE_2:
        return DEFAULT_BANDS[module.difficulty]
    return FULL_BAND


def _mirror(band: Band) -> Band:
    low, high = band
    return (1000 - high, 1000 - low)


def section_band(
    module_1: ScoredModule | None,
    module_2s: Sequence[ScoredModule],
    tallies: Tallies,
    default_bands: bool,
) -> Band:
    """The band a section is scored on: R25 rules 1-6, checked in order."""
    sat_m2 = next((m for m in module_2s if m.id in tallies), None)

    # 1. No Module 1: the band of the one Module 2
    if module_1 is None:
        only = sat_m2 or (module_2s[0] if len(module_2s) == 1 else None)
        return module_band(only, default_bands) if only else FULL_BAND
    # 2. No Module 2 rows
    if not module_2s:
        return FULL_BAND

    difficulties = frozenset(m.difficulty for m in module_2s)
    earned = earned_difficulty(*tallies.get(module_1.id, (0, 0)), difficulties)

    # 3. Never reached Module 2: the band of the one they would have been routed to
    if sat_m2 is None:
        routed = pick_module_2(module_2s, earned)
        return module_band(routed, default_bands) if routed else FULL_BAND
    # 4. A complete route: the band of the Module 2 actually sat
    if difficulties in COMPLETE_ROUTES:
        return module_band(sat_m2, default_bands)
    # 5. A single non-standard Module 2: Module 1 decided nothing
    if len(difficulties) == 1:
        return FULL_BAND
    # 6. Standard plus one of easier/harder: the band they earned
    if sat_m2.difficulty == earned:
        return module_band(sat_m2, default_bands)
    earned_module = next((m for m in module_2s if m.difficulty == earned), None)
    if earned_module is not None:
        return module_band(earned_module, default_bands)
    opposite = next((m for m in module_2s if m.difficulty == _OPPOSITE.get(earned)), None)
    if opposite is not None:
        return _mirror(module_band(opposite, default_bands))
    return DEFAULT_BANDS[earned] if default_bands else FULL_BAND


def section_tally(modules: Iterable[ScoredModule], tallies: Tallies) -> tuple[int, int] | None:
    """Σ correct and Σ scorable over the modules sat, or None if none were."""
    sat = [tallies[m.id] for m in modules if m.id in tallies]
    if not sat:
        return None
    return sum(c for c, _ in sat), sum(s for _, s in sat)


def section_score(
    modules: Collection[ScoredModule],
    section: SATSection,
    tallies: Tallies,
    default_bands: bool,
) -> int | None:
    """The scaled score for one section, or None when no module of it was sat."""
    module_1, module_2s = split_section(modules, section)
    in_section = ([module_1] if module_1 else []) + module_2s
    tally = section_tally(in_section, tallies)
    if tally is None:
        return None
    return scale(*tally, section_band(module_1, module_2s, tallies, default_bands))


def mock_total(section_scores: Iterable[int | None]) -> int | None:
    """A mock's total: the sum of the sections that have a score."""
    scored = [s for s in section_scores if s is not None]
    return sum(scored) if scored else None


def practice_total(rw: int | None, math: int | None) -> int | None:
    """A practice test's total, as it has always been: the sum, at least 400."""
    if not rw and not math:
        return None
    return max(400, (rw or 0) + (math or 0))

