"""Marking one answer (mock-test-prompt.md R23).

There is no numeric equivalence: `1/2` and `0.5` are different answers. The key lists
every accepted form, which is why it is a list. Normalising only removes differences
of spelling: whitespace, case, a leading "+", trailing zeros after a decimal point and
a missing leading zero.

Every place that decides whether a test answer is right (the score, the review, the
domain tallies and the results table) calls `is_correct`, so they can never disagree.
"""

import logging
import re
from collections.abc import Iterable

logger = logging.getLogger(__name__)

_NUMBER = re.compile(r"-?(\d+\.?\d*|\.\d+)")


def normalise(raw: str | None) -> str:
    text = "".join((raw or "").split()).casefold()
    if text.startswith("+"):
        text = text[1:]
    if _NUMBER.fullmatch(text):
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        if text.startswith("."):
            text = "0" + text
        if text.startswith("-."):
            text = "-0." + text[2:]
        if text in ("", "-", "-0"):
            text = "0"
    return text


def accepted_answers(key: Iterable[str] | str | None) -> set[str]:
    """The normalised forms a key accepts. Blank entries accept nothing."""
    if key is None:
        return set()
    if isinstance(key, str):
        key = [key]
    return {form for form in (normalise(str(k)) for k in key) if form}


def is_scorable(key: Iterable[str] | str | None) -> bool:
    """A question with an empty key is left out of every count, never marked wrong."""
    return bool(accepted_answers(key))


def is_answered(given: str | None) -> bool:
    return bool(normalise(given))


def is_correct(given: str | None, key: Iterable[str] | str | None) -> bool:
    answer = normalise(given)
    return bool(answer) and answer in accepted_answers(key)


def warn_if_keyless(question_id: int, key: Iterable[str] | str | None) -> None:
    if not is_scorable(key):
        logger.warning("Question %s has no answer key; it is left out of the score", question_id)
