"""
Class teaching records: lessons with attendance, and a teacher's periodic evaluation of a student.

Classes, enrolments, assignments and submissions live in `models/organization.py`; this module
adds what a teacher records around them. Every status here is a plain string (no DB enum).
"""

from datetime import datetime
from typing import Literal, get_args

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.base import TimestampMixin

LessonStatus = Literal["scheduled", "completed", "cancelled"]
AttendanceStatus = Literal["present", "absent", "late", "excused"]
AssignmentCategory = Literal["homework", "quiz", "classwork", "participation", "mock_test", "exam"]
# test and course_homework are graded automatically from the student's attempts;
# manual is submitted online (text or link) and offline is graded from paper
AssignmentType = Literal["test", "course_homework", "manual", "offline"]
SubmissionStatus = Literal["pending", "missing", "submitted", "graded"]

ASSIGNMENT_CATEGORIES: tuple[str, ...] = get_args(AssignmentCategory)
AUTO_GRADED_TYPES = ("test", "course_homework")


class ClassLesson(Base, TimestampMixin):
    __tablename__ = "class_lessons"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    class_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("classes.id", ondelete="CASCADE"), nullable=False, index=True
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    topic: Mapped[str | None] = mapped_column(String(255), nullable=True)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    duration_minutes: Mapped[int] = mapped_column(
        Integer, default=90, server_default="90", nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(20), default="scheduled", server_default="scheduled", nullable=False
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    materials_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_by_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )


class LessonAttendance(Base, TimestampMixin):
    __tablename__ = "lesson_attendance"
    __table_args__ = (UniqueConstraint("lesson_id", "student_id", name="uq_lesson_attendance"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    lesson_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("class_lessons.id", ondelete="CASCADE"), nullable=False
    )
    student_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    marked_by_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )


class StudentEvaluation(Base, TimestampMixin):
    """A teacher's report on one student for one period ("September 2026", "Week 3")."""

    __tablename__ = "student_evaluations"
    __table_args__ = (
        UniqueConstraint(
            "class_id", "student_id", "period_label", name="uq_student_evaluation_period"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    class_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("classes.id", ondelete="CASCADE"), nullable=False
    )
    student_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    teacher_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    period_label: Mapped[str] = mapped_column(String(50), nullable=False)

    # 1-5, or null when the teacher leaves one out
    attendance_rating: Mapped[int | None] = mapped_column(Integer, nullable=True)
    homework_rating: Mapped[int | None] = mapped_column(Integer, nullable=True)
    participation_rating: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reading_writing_rating: Mapped[int | None] = mapped_column(Integer, nullable=True)
    math_rating: Mapped[int | None] = mapped_column(Integer, nullable=True)
    discipline_rating: Mapped[int | None] = mapped_column(Integer, nullable=True)

    strengths: Mapped[str | None] = mapped_column(Text, nullable=True)
    improvements: Mapped[str | None] = mapped_column(Text, nullable=True)
    recommendation: Mapped[str | None] = mapped_column(Text, nullable=True)
    predicted_score: Mapped[int | None] = mapped_column(Integer, nullable=True)

    visible_to_student: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    # Set by the marketing team once they have passed it on to the parents
    shared_with_parents_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    shared_with_parents_by_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
