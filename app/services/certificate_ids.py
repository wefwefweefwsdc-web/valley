"""
Public, tamper-evident IDs for score-report certificates.

An ID looks like ``SV-1Z-ABCDEFGHJK``: the attempt id in base36, then the first 10
base32 characters of an HMAC-SHA256 over it. Anyone can read the attempt id back out,
but only the server can produce a tag that verifies, so IDs cannot be guessed or
forged by editing the number.
"""

import base64
import hashlib
import hmac
import re

from app.core.config import settings

_BASE36 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_TAG_LENGTH = 10
_MAX_ATTEMPT_ID = 2_147_483_647  # Postgres int4, the attempt id column type
_MAX_INPUT_LENGTH = 64  # a real ID is at most 20 characters

# No leading zero in the number, so every attempt has exactly one valid spelling
_ID_PATTERN = re.compile(r"SV-([1-9A-Z][0-9A-Z]{0,6})-([A-Z2-7]{10})")


def _base36(value: int) -> str:
    digits = ""
    while value:
        value, remainder = divmod(value, 36)
        digits = _BASE36[remainder] + digits
    return digits or "0"


def _tag(attempt_id: int) -> str:
    key = (settings.certificate_secret or settings.jwt_secret_key).encode()
    digest = hmac.new(key, f"sv-certificate:{attempt_id}".encode(), hashlib.sha256).digest()
    return base64.b32encode(digest).decode("ascii")[:_TAG_LENGTH]


def make_certificate_id(attempt_id: int) -> str:
    """The certificate ID printed on an attempt's score report."""
    if not 0 < attempt_id <= _MAX_ATTEMPT_ID:
        raise ValueError(f"attempt id out of range: {attempt_id}")
    return f"SV-{_base36(attempt_id)}-{_tag(attempt_id)}"


def parse_certificate_id(value: str) -> int | None:
    """The attempt id behind a certificate ID, or None when it is malformed or forged.

    Case-insensitive and whitespace-tolerant (people retype these by hand). Never raises.
    """
    if not isinstance(value, str) or len(value) > _MAX_INPUT_LENGTH or not value.isascii():
        return None
    match = _ID_PATTERN.fullmatch(value.strip().upper())
    if not match:
        return None
    attempt_id = int(match.group(1), 36)
    if not 0 < attempt_id <= _MAX_ATTEMPT_ID:
        return None
    if not hmac.compare_digest(match.group(2), _tag(attempt_id)):
        return None
    return attempt_id
