"""Codes people read aloud and type: mock access codes, poll codes, sitting IDs.

No I, O, 0 or 1, so nothing can be misread, and drawn with `secrets` so a code
can't be predicted from earlier ones.
"""

import secrets

SAFE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 6


def random_code(length: int = CODE_LENGTH) -> str:
    return "".join(secrets.choice(SAFE_ALPHABET) for _ in range(length))


def normalise_code(raw: str) -> str:
    """What the student typed, as it is stored: upper case, spaces and dashes removed."""
    return raw.strip().upper().replace(" ", "").replace("-", "")
