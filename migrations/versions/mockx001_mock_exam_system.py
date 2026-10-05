"""mock exam system: sitting settings, entries, events, figure blobs

Revision ID: mockx001
Revises: class001
Create Date: 2026-09-28

Additive only: every new column is nullable or has a server default, so existing
tests, attempts and certificates read exactly as before.

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "mockx001"
down_revision: str | None = "class001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    ]


def _user_fk(name: str, ondelete: str, nullable: bool) -> sa.Column:
    return sa.Column(
        name, sa.Integer(), sa.ForeignKey("users.id", ondelete=ondelete), nullable=nullable
    )


def _flag(name: str, default: str) -> sa.Column:
    return sa.Column(name, sa.Boolean(), server_default=sa.text(default), nullable=False)


def upgrade() -> None:
    # --- tests: sitting settings ---
    op.add_column("tests", _user_fk("owner_id", "SET NULL", nullable=True))
    op.create_index("ix_tests_owner_id", "tests", ["owner_id"])
    op.add_column("tests", sa.Column("break_minutes", sa.Integer(), nullable=True))
    op.add_column("tests", _flag("calculator_allowed", "true"))
    op.add_column("tests", _flag("require_queue", "false"))
    op.add_column("tests", _flag("require_call", "false"))
    op.add_column("tests", sa.Column("meeting_url", sa.String(500), nullable=True))
    op.add_column("tests", _flag("review_released", "false"))
    op.add_column("tests", sa.Column("review_on_submit", sa.Boolean(), nullable=True))
    op.add_column("tests", sa.Column("launched_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("tests", sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True))

    # Until now closing a mock opened its review. Keep that for mocks already closed,
    # so no student loses a review they could already see.
    op.execute(
        "UPDATE tests SET review_released = true "
        "WHERE is_mock = true AND mock_status = 'expired'"
    )

    # --- test_modules ---
    op.add_column("test_modules", sa.Column("title", sa.String(200), nullable=True))
    op.add_column("test_modules", sa.Column("scale_min", sa.Integer(), nullable=True))
    op.add_column("test_modules", sa.Column("scale_max", sa.Integer(), nullable=True))

    # --- test_attempts: server clock and answer sheet of a mock sitting ---
    for name in ("deadline_at", "module_deadline_at", "on_break_until"):
        op.add_column("test_attempts", sa.Column(name, sa.DateTime(timezone=True), nullable=True))
    op.add_column("test_attempts", _flag("is_auto_submitted", "false"))
    op.add_column("test_attempts", sa.Column("answer_sheet", sa.JSON(), nullable=True))
    for name in ("answered_count", "correct_count", "time_taken_seconds"):
        op.add_column("test_attempts", sa.Column(name, sa.Integer(), nullable=True))

    # --- module_results ---
    op.add_column("module_results", sa.Column("scorable_count", sa.Integer(), nullable=True))
    op.add_column("module_results", sa.Column("answered_count", sa.Integer(), nullable=True))
    op.add_column("module_results", _flag("is_auto_submitted", "false"))

    # --- mock_entries ---
    op.create_table(
        "mock_entries",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "test_id",
            sa.Integer(),
            sa.ForeignKey("tests.id", ondelete="CASCADE"),
            nullable=False,
        ),
        _user_fk("user_id", "CASCADE", nullable=False),
        sa.Column("display_id", sa.String(12), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column(
            "attempt_id",
            sa.Integer(),
            sa.ForeignKey("test_attempts.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        _user_fk("decided_by_id", "SET NULL", nullable=True),
        sa.Column("refusal_reason", sa.String(300), nullable=True),
        sa.Column("extension_minutes", sa.Integer(), server_default="0", nullable=False),
        sa.Column("fullscreen_exits", sa.Integer(), server_default="0", nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
        *_timestamps(),
        sa.UniqueConstraint("test_id", "user_id", name="uq_mock_entry_test_user"),
        sa.UniqueConstraint("display_id", name="uq_mock_entries_display_id"),
        sa.UniqueConstraint("attempt_id", name="uq_mock_entries_attempt_id"),
    )
    op.create_index("ix_mock_entries_user_id", "mock_entries", ["user_id"])
    op.create_index("ix_mock_entries_test_status", "mock_entries", ["test_id", "status"])
    op.create_index("ix_mock_entries_test_created", "mock_entries", ["test_id", "created_at"])

    # --- mock_events ---
    op.create_table(
        "mock_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "entry_id",
            sa.Integer(),
            sa.ForeignKey("mock_entries.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(30), nullable=False),
        _user_fk("actor_id", "SET NULL", nullable=True),
        sa.Column("note", sa.String(300), nullable=True),
        *_timestamps(),
    )
    op.create_index("ix_mock_events_entry_id", "mock_events", ["entry_id"])

    # --- figure_blobs ---
    op.create_table(
        "figure_blobs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("storage_key", sa.String(64), nullable=False),
        sa.Column(
            "test_id",
            sa.Integer(),
            sa.ForeignKey("tests.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("content_type", sa.String(50), nullable=False),
        sa.Column("byte_size", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("data", sa.LargeBinary(), nullable=False),
        _user_fk("created_by_id", "SET NULL", nullable=True),
        *_timestamps(),
        sa.UniqueConstraint("storage_key", name="uq_figure_blobs_storage_key"),
    )
    op.create_index("ix_figure_blobs_test_id", "figure_blobs", ["test_id"])


def downgrade() -> None:
    op.drop_index("ix_figure_blobs_test_id", table_name="figure_blobs")
    op.drop_table("figure_blobs")
    op.drop_index("ix_mock_events_entry_id", table_name="mock_events")
    op.drop_table("mock_events")
    op.drop_index("ix_mock_entries_test_created", table_name="mock_entries")
    op.drop_index("ix_mock_entries_test_status", table_name="mock_entries")
    op.drop_index("ix_mock_entries_user_id", table_name="mock_entries")
    op.drop_table("mock_entries")

    for name in ("is_auto_submitted", "answered_count", "scorable_count"):
        op.drop_column("module_results", name)

    for name in (
        "time_taken_seconds",
        "correct_count",
        "answered_count",
        "answer_sheet",
        "is_auto_submitted",
        "on_break_until",
        "module_deadline_at",
        "deadline_at",
    ):
        op.drop_column("test_attempts", name)

    for name in ("scale_max", "scale_min", "title"):
        op.drop_column("test_modules", name)

    for name in (
        "closed_at",
        "launched_at",
        "review_on_submit",
        "review_released",
        "meeting_url",
        "require_call",
        "require_queue",
        "calculator_allowed",
        "break_minutes",
    ):
        op.drop_column("tests", name)
    # Dropping the column drops its foreign key too
    op.drop_index("ix_tests_owner_id", table_name="tests")
    op.drop_column("tests", "owner_id")
