"""Which module comes next (mock-test-prompt.md R24, decision D8).

Module 2 is chosen from the Module 1 share, correct / scorable (0 when nothing is scorable):
- a two-band section (easier and harder, no standard Module 2), the real SAT shape:
  harder at 0.55 or more, otherwise easier;
- any other section: harder at 0.70 or more, easier at 0.40 or less, standard between.

Shares are exact fractions, so 15/27 routes the same on every machine; the cuts are
written as fractions because (0.7 + 0.4) / 2 is 0.5499999999999999 in floating point.

The next module is derived from the results so far, never stored ahead of time.
"""

from collections.abc import Collection, Iterable, Sequence
from fractions import Fraction
from typing import Literal, NamedTuple, Protocol, TypeVar

from app.models.enums import ModuleDifficulty, SATModule, SATSection

TWO_BAND_CUT = Fraction(55, 100)
HARDER_CUT = Fraction(70, 100)
EASIER_CUT = Fraction(40, 100)

SECTION_ORDER = (SATSection.READING_WRITING, SATSection.MATH)

# Module 2 sets where Module 1 always decides between modules that exist
COMPLETE_ROUTES = (
    frozenset({ModuleDifficulty.STANDARD}),
    frozenset({ModuleDifficulty.EASIER, ModuleDifficulty.HARDER}),
    frozenset({ModuleDifficulty.EASIER, ModuleDifficulty.STANDARD, ModuleDifficulty.HARDER}),
)

# If the earned Module 2 doesn't exist, the nearest one in this order is sat instead
_FALLBACK = {
    ModuleDifficulty.HARDER: (
        ModuleDifficulty.HARDER, ModuleDifficulty.STANDARD, ModuleDifficulty.EASIER,
    ),
    ModuleDifficulty.EASIER: (
        ModuleDifficulty.EASIER, ModuleDifficulty.STANDARD, ModuleDifficulty.HARDER,
    ),
    ModuleDifficulty.STANDARD: (
        ModuleDifficulty.STANDARD, ModuleDifficulty.EASIER, ModuleDifficulty.HARDER,
    ),
}


class ModuleLike(Protocol):
    id: int
    section: SATSection
    module: SATModule
    difficulty: ModuleDifficulty
    order_index: int


M = TypeVar("M", bound=ModuleLike)


def share(correct: int, scorable: int) -> Fraction:
    return Fraction(correct, scorable) if scorable else Fraction(0)


def is_two_band(difficulties: Collection[ModuleDifficulty]) -> bool:
    present = set(difficulties)
    return ModuleDifficulty.STANDARD not in present and {
        ModuleDifficulty.EASIER, ModuleDifficulty.HARDER,
    } <= present


def earned_difficulty(
    correct: int, scorable: int, m2_difficulties: Collection[ModuleDifficulty]
) -> ModuleDifficulty:
    s = share(correct, scorable)
    if is_two_band(m2_difficulties):
        return ModuleDifficulty.HARDER if s >= TWO_BAND_CUT else ModuleDifficulty.EASIER
    if s >= HARDER_CUT:
        return ModuleDifficulty.HARDER
    if s <= EASIER_CUT:
        return ModuleDifficulty.EASIER
    return ModuleDifficulty.STANDARD


def _in_order(modules: Iterable[M]) -> list[M]:
    return sorted(modules, key=lambda m: (m.order_index, m.id))


def pick_module_2(module_2s: Sequence[M], earned: ModuleDifficulty) -> M | None:
    """The Module 2 to sit: the earned one, else the nearest that exists."""
    by_difficulty: dict[ModuleDifficulty, M] = {}
    for m in _in_order(module_2s):
        by_difficulty.setdefault(m.difficulty, m)
    for difficulty in _FALLBACK[earned]:
        if difficulty in by_difficulty:
            return by_difficulty[difficulty]
    return None


def split_section(
    modules: Iterable[M], section: SATSection
) -> tuple[M | None, list[M]]:
    """A section's Module 1 (first by order, if any) and its Module 2 rows."""
    in_section = _in_order(m for m in modules if m.section == section)
    module_1 = next((m for m in in_section if m.module == SATModule.MODULE_1), None)
    return module_1, [m for m in in_section if m.module == SATModule.MODULE_2]


def next_module(
    modules: Sequence[M],
    tallies: dict[int, tuple[int, int]],
    sections: Sequence[SATSection] = SECTION_ORDER,
) -> M | None:
    """The module to sit next, or None when the route is finished.

    `tallies` maps each module already sat to (correct, scorable). Sections are taken in
    order; within one: a lone Module 2 with no Module 1 is sat as is, Module 1 comes
    first, and the Module 2 follows the routing rule.
    """
    for section in sections:
        module_1, module_2s = split_section(modules, section)
        if module_1 is None:
            if len(module_2s) == 1 and module_2s[0].id not in tallies:
                return module_2s[0]
            continue
        if module_1.id not in tallies:
            return module_1
        if not module_2s or any(m.id in tallies for m in module_2s):
            continue
        correct, scorable = tallies[module_1.id]
        earned = earned_difficulty(correct, scorable, [m.difficulty for m in module_2s])
        return pick_module_2(module_2s, earned)
    return None


RouteState = Literal["complete", "partial", "blocked", "empty"]


class SectionRoute(NamedTuple):
    state: RouteState
    note: str  # one plain sentence; empty when complete or empty


def classify_section(
    slots: Iterable[tuple[SATModule, ModuleDifficulty]],
) -> SectionRoute:
    """How a section's modules route (mock-test-prompt.md R8).

    complete: Module 1 always decides between Module 2s that exist.
    partial: it can be sat, and launches with the note.
    blocked: it can't launch. empty: no module at all, which is fine.
    """
    module_1s: list[ModuleDifficulty] = []
    module_2s: set[ModuleDifficulty] = set()
    for module, difficulty in slots:
        if module == SATModule.MODULE_1:
            module_1s.append(difficulty)
        else:
            module_2s.add(difficulty)

    if not module_1s and not module_2s:
        return SectionRoute("empty", "")
    if any(d != ModuleDifficulty.STANDARD for d in module_1s):
        return SectionRoute("blocked", "Module 1 must be standard. Delete the other Module 1.")
    if not module_1s:
        if len(module_2s) == 1:
            return SectionRoute("partial", "There is no Module 1, so everyone sits this Module 2.")
        return SectionRoute(
            "blocked", "Several Module 2s need a Module 1 to choose between them."
        )
    if ModuleDifficulty.HARDER in module_2s and ModuleDifficulty.EASIER not in module_2s:
        return SectionRoute("blocked", "A harder Module 2 needs an easier Module 2 beside it.")
    if frozenset(module_2s) in COMPLETE_ROUTES:
        return SectionRoute("complete", "")
    if not module_2s:
        return SectionRoute("partial", "The section ends after Module 1.")
    if module_2s == {ModuleDifficulty.EASIER}:
        return SectionRoute(
            "partial",
            "With only an easier Module 2, Module 1 decides nothing: everyone sits it "
            "and is scored on the full 200-800 band.",
        )
    # Standard and easier, no harder
    return SectionRoute(
        "partial",
        "A student who earns the harder Module 2 sits the standard one, "
        "scored on the harder band.",
    )
