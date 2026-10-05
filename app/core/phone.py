"""Phone numbers are stored in E.164 form, e.g. +998901234567."""

import re
from typing import Annotated

from pydantic import AfterValidator, StringConstraints
from pydantic_core import PydanticCustomError

PHONE_ERROR = "Enter a valid phone number with country code, e.g. +998 90 123 45 67"

_SEPARATORS = re.compile(r"[\s\-.()]")
_E164 = re.compile(r"\+[1-9][0-9]{7,14}")


def normalize_phone(value: str) -> str:
    """Return `value` in E.164 form, or raise ValueError."""
    phone = _SEPARATORS.sub("", value)
    if phone.startswith("00"):
        phone = "+" + phone[2:]
    elif phone.startswith("998") and len(phone) == 12:
        # Uzbek numbers are often typed without the plus
        phone = "+" + phone
    if not _E164.fullmatch(phone):
        raise ValueError(PHONE_ERROR)
    return phone


def _to_e164(value: str) -> str:
    try:
        return normalize_phone(value)
    except ValueError as e:
        # A custom error keeps pydantic's "Value error, " prefix out of the message
        raise PydanticCustomError("phone_invalid", str(e)) from None


def _optional(value: str | None) -> str | None:
    """A blank value means "no phone", so an empty form field can clear it."""
    if value is None or not value.strip():
        return None
    return _to_e164(value)


_RawPhone = Annotated[str, StringConstraints(max_length=50)]

# Pydantic field types
PhoneNumber = Annotated[_RawPhone, AfterValidator(_to_e164)]
OptionalPhoneNumber = Annotated[_RawPhone | None, AfterValidator(_optional)]
