"""student_profiles

Revision ID: mkt001
Revises: roles001
Create Date: 2026-09-25

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "mkt001"
down_revision: str | None = "roles001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "student_profiles",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("father_phone", sa.String(32), nullable=True),
        sa.Column("mother_phone", sa.String(32), nullable=True),
        sa.Column("goal", sa.Text(), nullable=True),
        sa.Column("target_score", sa.Integer(), nullable=True),
        sa.Column(
            "university_preferences", sa.JSON(), server_default=sa.text("'[]'"), nullable=False
        ),
        sa.Column("parents_goals", sa.Text(), nullable=True),
        sa.Column("lead_source", sa.String(20), nullable=True),
        sa.Column("marketing_status", sa.String(20), server_default="new", nullable=False),
        sa.Column("marketing_notes", sa.Text(), nullable=True),
        sa.Column("last_contacted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_by_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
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
    )
    op.create_index("ix_student_profiles_user_id", "student_profiles", ["user_id"], unique=True)
    op.create_index(
        "ix_student_profiles_marketing_status", "student_profiles", ["marketing_status"]
    )


def downgrade() -> None:
    op.drop_index("ix_student_profiles_marketing_status", table_name="student_profiles")
    op.drop_index("ix_student_profiles_user_id", table_name="student_profiles")
    op.drop_table("student_profiles")
