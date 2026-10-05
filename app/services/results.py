"""Ranking a mock's results table (mock-test-prompt.md R26).

Only finished sittings get a rank. Everyone else stays in the table with a blank rank,
listed after the ranked rows, so a no-show is never ranked in the middle.

Ranking is competition style (1, 2, 2, 4): equal performance shares a rank. That is
common, because everyone auto-submitted at the deadline has the same time. The
tie-break key only fixes the order of rows that share a rank.
"""

from collections.abc import Callable, Iterable
from typing import Any, TypeVar

T = TypeVar("T")
Key = tuple[Any, ...]


def modular_performance(total: int | None, correct: int, time_taken: int) -> tuple[int, int, int]:
    """Sort key for a modular paper, best first: higher total, more correct, less time."""
    return (-(total or 0), -correct, time_taken)


def competition_rank(
    rows: Iterable[T],
    performance: Callable[[T], Key | None],
    tiebreak: Callable[[T], Key] = lambda _: (),
) -> list[tuple[T, int | None]]:
    """Rows in table order, each with its rank; None marks a row that isn't ranked.

    `performance` returns a sortable key (lower is better) for a ranked row, and None
    for a row that doesn't get a rank.
    """
    ranked: list[tuple[T, Key]] = []
    unranked: list[T] = []
    for row in rows:
        key = performance(row)
        if key is None:
            unranked.append(row)
        else:
            ranked.append((row, key))
    ranked.sort(key=lambda pair: (pair[1], tiebreak(pair[0])))

    table: list[tuple[T, int | None]] = []
    rank = 0
    previous: Key | None = None
    for position, (row, key) in enumerate(ranked, start=1):
        if position == 1 or key != previous:
            rank = position
            previous = key
        table.append((row, rank))
    table.extend((row, None) for row in unranked)
    return table
