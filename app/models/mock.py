"""
Mock sittings: one entry per student per mock, its audit log, and figure bytes.

A MockEntry exists from the moment a student joins with the access code, before any
TestAttempt. The attempt is created and linked only when the student starts, so
certificates, score history and every other reader of test_attempts are unchanged.

Statuses are plain strings (String(20)) with a Python enum, so adding a status never
needs a migration.
"""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, deferred, mapped_column

from app.core.database import Base
from app.models.base import TimestampMixin


class MockEntryStatus(StrEnum):
    WAITING = "waiting"  # joined; staff have not approved yet
    APPROVED = "approved"  # may start
    IN_PROGRESS = "in_progress"
    SUBMITTED = "submitted"  # terminal
    REFUSED = "refused"  # staff may reopen it
    EXPIRED = "expired"  # terminal: the mock closed before they started


TERMINAL_ENTRY_STATUSES = frozenset({MockEntryStatus.SUBMITTED, MockEntryStatus.EXPIRED})


class MockEventKind(StrEnum):
    ENTERED = "entered"
    APPROVED = "approved"
    REFUSED = "refused"
    REOPENED = "reopened"
    STARTED = "started"
    FULLSCREEN_EXIT = "fullscreen_exit"
    MODULE_SUBMITTED = "module_submitted"
    BREAK_STARTED = "break_started"
    BREAK_ENDED = "break_ended"
    SUBMITTED = "submitted"
    AUTO_SUBMITTED = "auto_submitted"
    EXPIRED = "expired"
    EXTENDED = "extended"


class MockEntry(Base, TimestampMixin):
    """A student's seat in one mock. created_at orders the waiting queue."""

    __tablename__ = "mock_entries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    test_id: Mapped[int] = mapped_column(
        ForeignKey("tests.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # The student's ID for the sitting (and their name in the video call); unique
    # across every mock
    display_id: Mapped[str] = mapped_column(String(12), nullable=False, unique=True)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=MockEntryStatus.WAITING
    )

    # Set at start; the attempt holds the clock, the answer sheet and the scores
    attempt_id: Mapped[int | None] = mapped_column(
        ForeignKey("test_attempts.id", ondelete="SET NULL"), nullable=True, unique=True
    )

    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    refusal_reason: Mapped[str | None] = mapped_column(String(300))

    extension_minutes: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    fullscreen_exits: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("test_id", "user_id", name="uq_mock_entry_test_user"),
        Index("ix_mock_entries_test_status", "test_id", "status"),
        Index("ix_mock_entries_test_created", "test_id", "created_at"),
    )


class MockEvent(Base, TimestampMixin):
    """Audit log of an entry. created_at is when it happened; actor is NULL for the system."""

    __tablename__ = "mock_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    entry_id: Mapped[int] = mapped_column(
        ForeignKey("mock_entries.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(30), nullable=False)
    actor_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    note: Mapped[str | None] = mapped_column(String(300))


class FigureBlob(Base, TimestampMixin):
    """Image bytes for a question figure, served through an authenticated endpoint.

    The bytes column is deferred: select it only when serving the image. Nothing links
    a blob to its question, so every path that deletes a question deletes its blobs;
    deleting the test removes them all through the foreign key.
    """

    __tablename__ = "figure_blobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    storage_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    test_id: Mapped[int | None] = mapped_column(
        ForeignKey("tests.id", ondelete="CASCADE"), nullable=True, index=True
    )
    content_type: Mapped[str] = mapped_column(String(50), nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    data: Mapped[bytes] = deferred(mapped_column(LargeBinary, nullable=False))
    created_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
