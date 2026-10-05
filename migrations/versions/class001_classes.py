"""classes: lessons, attendance, gradebook columns, evaluations

Revision ID: class001
Revises: mkt001
Create Date: 2026-09-26

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "class001"
down_revision: str | None = "mkt001"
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


def upgrade() -> None:
    op.add_column("classes", sa.Column("grading_weights", sa.JSON(), nullable=True))

    op.create_table(
        "class_lessons",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "class_id",
            sa.Integer(),
            sa.ForeignKey("classes.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("topic", sa.String(255), nullable=True),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("duration_minutes", sa.Integer(), server_default="90", nullable=False),
        sa.Column("status", sa.String(20), server_default="scheduled", nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("materials_url", sa.String(500), nullable=True),
        _user_fk("created_by_id", "SET NULL", nullable=True),
        *_timestamps(),
    )
    op.create_index("ix_class_lessons_class_id", "class_lessons", ["class_id"])
    op.create_index("ix_class_lessons_starts_at", "class_lessons", ["starts_at"])

    op.create_table(
        "lesson_attendance",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "lesson_id",
            sa.Integer(),
            sa.ForeignKey("class_lessons.id", ondelete="CASCADE"),
            nullable=False,
        ),
        _user_fk("student_id", "CASCADE", nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("note", sa.String(500), nullable=True),
        _user_fk("marked_by_id", "SET NULL", nullable=True),
        *_timestamps(),
        sa.UniqueConstraint("lesson_id", "student_id", name="uq_lesson_attendance"),
    )
    op.create_index("ix_lesson_attendance_student_id", "lesson_attendance", ["student_id"])

    op.add_column(
        "assignments",
        sa.Column("category", sa.String(20), server_default="homework", nullable=False),
    )
    op.add_column(
        "assignments", sa.Column("max_score", sa.Float(), server_default="100", nullable=False)
    )
    op.add_column(
        "assignments",
        sa.Column(
            "course_topic_id",
            sa.Integer(),
            sa.ForeignKey("course_topics.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "assignments",
        sa.Column(
            "lesson_id",
            sa.Integer(),
            sa.ForeignKey("class_lessons.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index("ix_assignments_course_topic_id", "assignments", ["course_topic_id"])
    op.create_index("ix_assignments_lesson_id", "assignments", ["lesson_id"])

    op.add_column("assignment_submissions", sa.Column("content", sa.Text(), nullable=True))
    op.add_column(
        "assignment_submissions", sa.Column("attachment_url", sa.String(500), nullable=True)
    )
    op.add_column(
        "assignment_submissions",
        sa.Column("is_late", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )

    # The old unique key included test_attempt_id, so rows without an attempt (NULL) could
    # repeat. Keep the newest row per (assignment, student), then enforce one per student.
    op.execute(
        "DELETE FROM assignment_submissions WHERE id NOT IN ("
        "SELECT keep_id FROM (SELECT MAX(id) AS keep_id FROM assignment_submissions "
        "GROUP BY assignment_id, student_id) AS newest)"
    )
    if op.get_context().dialect.name == "postgresql":
        op.execute("ALTER TABLE assignment_submissions DROP CONSTRAINT IF EXISTS uq_submission")
    else:
        with op.batch_alter_table("assignment_submissions") as batch:
            batch.drop_constraint("uq_submission", type_="unique")
    op.create_unique_constraint(
        "uq_submission_student", "assignment_submissions", ["assignment_id", "student_id"]
    )

    op.create_table(
        "student_evaluations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "class_id",
            sa.Integer(),
            sa.ForeignKey("classes.id", ondelete="CASCADE"),
            nullable=False,
        ),
        _user_fk("student_id", "CASCADE", nullable=False),
        _user_fk("teacher_id", "SET NULL", nullable=True),
        sa.Column("period_label", sa.String(50), nullable=False),
        sa.Column("attendance_rating", sa.Integer(), nullable=True),
        sa.Column("homework_rating", sa.Integer(), nullable=True),
        sa.Column("participation_rating", sa.Integer(), nullable=True),
        sa.Column("reading_writing_rating", sa.Integer(), nullable=True),
        sa.Column("math_rating", sa.Integer(), nullable=True),
        sa.Column("discipline_rating", sa.Integer(), nullable=True),
        sa.Column("strengths", sa.Text(), nullable=True),
        sa.Column("improvements", sa.Text(), nullable=True),
        sa.Column("recommendation", sa.Text(), nullable=True),
        sa.Column("predicted_score", sa.Integer(), nullable=True),
        sa.Column(
            "visible_to_student", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("shared_with_parents_at", sa.DateTime(timezone=True), nullable=True),
        _user_fk("shared_with_parents_by_id", "SET NULL", nullable=True),
        *_timestamps(),
        sa.UniqueConstraint(
            "class_id", "student_id", "period_label", name="uq_student_evaluation_period"
        ),
    )
    op.create_index("ix_student_evaluations_student_id", "student_evaluations", ["student_id"])


def downgrade() -> None:
    op.drop_index("ix_student_evaluations_student_id", table_name="student_evaluations")
    op.drop_table("student_evaluations")

    # (assignment_id, student_id) is unique, so the old three-column key holds as well
    op.drop_constraint("uq_submission_student", "assignment_submissions", type_="unique")
    op.create_unique_constraint(
        "uq_submission",
        "assignment_submissions",
        ["assignment_id", "student_id", "test_attempt_id"],
    )
    op.drop_column("assignment_submissions", "is_late")
    op.drop_column("assignment_submissions", "attachment_url")
    op.drop_column("assignment_submissions", "content")

    # Dropping a column drops its foreign key too
    op.drop_index("ix_assignments_lesson_id", table_name="assignments")
    op.drop_index("ix_assignments_course_topic_id", table_name="assignments")
    op.drop_column("assignments", "lesson_id")
    op.drop_column("assignments", "course_topic_id")
    op.drop_column("assignments", "max_score")
    op.drop_column("assignments", "category")

    op.drop_index("ix_lesson_attendance_student_id", table_name="lesson_attendance")
    op.drop_table("lesson_attendance")
    op.drop_index("ix_class_lessons_starts_at", table_name="class_lessons")
    op.drop_index("ix_class_lessons_class_id", table_name="class_lessons")
    op.drop_table("class_lessons")

    op.drop_column("classes", "grading_weights")
