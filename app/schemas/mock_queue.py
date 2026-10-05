"""Schemas for launching, joining and running a mock sitting (mock-test-prompt.md R15, R16, R19)."""

import re
from datetime import datetime
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, field_validator

from app.schemas.base import BaseSchema

# The call services a sitting may use; any subdomain of them too (us02web.zoom.us)
MEETING_HOSTS = ("zoom.us", "zoom.com", "meet.google.com", "teams.microsoft.com")
_HOST_NAME = re.compile(r"[a-z0-9.-]+")
MEETING_URL_MAX = 500
REASON_MAX = 300

EntryStatus = Literal["waiting", "approved", "in_progress", "submitted", "refused", "expired"]
QueueTab = Literal["waiting", "approved", "in_progress", "submitted", "refused", "all"]


def check_meeting_url(raw: str | None) -> str | None:
    """The call link as stored, or None for no link.

    Only an https link to Zoom, Google Meet or Microsoft Teams, with no user name or
    password and no port other than 443: students open it from the waiting room.
    """
    value = raw.strip() if raw else ""
    if not value:
        return None
    if len(value) > MEETING_URL_MAX:
        raise ValueError(f"The call link can be at most {MEETING_URL_MAX} characters.")
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("The call link can't contain spaces.")
    # A browser reads a backslash as a slash, so https://evil.com\.zoom.us opens evil.com
    if "\\" in value:
        raise ValueError("That isn't a valid link.")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise ValueError("That isn't a valid link.") from None
    if parts.scheme.lower() != "https":
        raise ValueError("The call link must start with https://.")
    if "@" in parts.netloc:
        raise ValueError("The call link can't contain a user name or password.")
    host = (parts.hostname or "").lower()
    # A plain host name only: an escape such as %5c or %2f could end the host early
    if not _HOST_NAME.fullmatch(host):
        raise ValueError("That isn't a valid link.")
    if not any(host == allowed or host.endswith("." + allowed) for allowed in MEETING_HOSTS):
        raise ValueError("Use a Zoom, Google Meet or Microsoft Teams link.")
    if port is not None and port != 443:
        raise ValueError("The call link can't name a port.")
    return value


def _clean_reason(value: str | None) -> str | None:
    value = value.strip() if value else None
    if value and len(value) > REASON_MAX:
        raise ValueError(f"Keep the reason to {REASON_MAX} characters.")
    return value or None


class LaunchRequest(BaseSchema):
    meeting_url: str | None = Field(default=None, max_length=2000)

    @field_validator("meeting_url")
    @classmethod
    def _meeting_url(cls, value: str | None) -> str | None:
        return check_meeting_url(value)


class JoinRequest(BaseSchema):
    code: str = Field(max_length=20)


class RefuseRequest(BaseSchema):
    reason: str | None = Field(default=None, max_length=2000)

    @field_validator("reason")
    @classmethod
    def _reason(cls, value: str | None) -> str | None:
        return _clean_reason(value)


class ExtendRequest(BaseSchema):
    minutes: int = Field(ge=1, le=180)
    reason: str | None = Field(default=None, max_length=2000)

    @field_validator("reason")
    @classmethod
    def _reason(cls, value: str | None) -> str | None:
        return _clean_reason(value)


class BulkApproveRequest(BaseSchema):
    entry_ids: list[int] = Field(min_length=1, max_length=200)

    @field_validator("entry_ids")
    @classmethod
    def _unique(cls, value: list[int]) -> list[int]:
        return list(dict.fromkeys(value))


class BulkApproveResponse(BaseSchema):
    approved: int
    skipped: int


class LaunchResponse(BaseSchema):
    mock_status: str
    launched_at: datetime | None
    meeting_url: str | None
    mock_code: str | None
    # Partial routes the paper launched with
    notes: list[str]


class CloseResponse(BaseSchema):
    mock_status: str
    closed_at: datetime | None
    handed_in: int
    expired: int


class MockEntryState(BaseSchema):
    """What a student's lobby shows. Looked up by (test, student): never by entry id."""

    test_id: int
    title: str
    status: EntryStatus
    display_id: str
    paper_status: str
    require_queue: bool
    require_call: bool
    # Only while the paper is open and the entry isn't finished
    meeting_url: str | None
    # Place in the waiting queue, counting from 1; None unless waiting
    people_ahead: int | None
    joined_at: datetime
    decided_at: datetime | None
    refusal_reason: str | None
    attempt_id: int | None
    extension_minutes: int
    module_count: int
    section_count: int
    break_minutes: int
    total_minutes: int
    calculator_allowed: bool
    review_on_submit: bool
    started_at: datetime | None
    deadline_at: datetime | None
    # Only while in progress: on whichever clock runs now (the module's, the break's)
    remaining_seconds: int | None
    # Only while in progress: where the sitting stands, and the clock that runs
    phase: Literal["not_started", "module", "break", "finished"] | None
    module_deadline_at: datetime | None
    on_break_until: datetime | None
    server_now: datetime


class QueueRow(BaseSchema):
    """One entry in the staff queue. No email, phone or score."""

    entry_id: int
    display_id: str
    name: str
    status: EntryStatus
    extension_minutes: int
    is_auto_submitted: bool
    refusal_reason: str | None
    joined_at: datetime
    decided_at: datetime | None
    waited_seconds: int
    answered: int | None
    remaining_seconds: int | None
    started_at: datetime | None
    submitted_at: datetime | None
    last_seen_at: datetime | None
    fullscreen_exits: int
    attempt_id: int | None


class QueuePaper(BaseSchema):
    test_id: int
    title: str
    mock_status: str | None
    mock_code: str | None
    require_queue: bool
    require_call: bool
    meeting_url: str | None
    launched_at: datetime | None
    closed_at: datetime | None
    review_released: bool


class QueueCounts(BaseSchema):
    waiting: int = 0
    approved: int = 0
    in_progress: int = 0
    submitted: int = 0
    refused: int = 0
    expired: int = 0
    all: int = 0


class QueueResponse(BaseSchema):
    paper: QueuePaper
    # The whole paper, whatever the tab or search
    counts: QueueCounts
    rows: list[QueueRow]
    server_now: datetime
    # More rows match than the list holds
    truncated: bool
