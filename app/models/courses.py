from datetime import UTC, datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, JSON, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.base import TimestampMixin


class Course(Base, TimestampMixin):
    __tablename__ = "courses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    cover_color: Mapped[str] = mapped_column(String(20), default="#4F46E5", server_default="#4F46E5")
    order_index: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    is_published: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")

    topics: Mapped[list["CourseTopic"]] = relationship(
        "CourseTopic", back_populates="course", cascade="all, delete-orphan",
        order_by="CourseTopic.order_index"
    )
    enrollments: Mapped[list["CourseEnrollment"]] = relationship(
        "CourseEnrollment", back_populates="course", cascade="all, delete-orphan"
    )


class CourseTopic(Base, TimestampMixin):
    __tablename__ = "course_topics"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    course_id: Mapped[int] = mapped_column(Integer, ForeignKey("courses.id", ondelete="CASCADE"), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    order_index: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    course: Mapped["Course"] = relationship("Course", back_populates="topics")
    lessons: Mapped[list["TopicLesson"]] = relationship(
        "TopicLesson", back_populates="topic", cascade="all, delete-orphan",
        order_by="TopicLesson.order_index"
    )
    homework_pool: Mapped[list["HomeworkPool"]] = relationship(
        "HomeworkPool", back_populates="topic", cascade="all, delete-orphan",
        order_by="HomeworkPool.order_index"
    )
    homework_attempts: Mapped[list["HomeworkAttempt"]] = relationship(
        "HomeworkAttempt", back_populates="topic", cascade="all, delete-orphan"
    )


class TopicLesson(Base, TimestampMixin):
    __tablename__ = "topic_lessons"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    topic_id: Mapped[int] = mapped_column(Integer, ForeignKey("course_topics.id", ondelete="CASCADE"), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    video_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    duration_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    order_index: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    is_published: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")

    topic: Mapped["CourseTopic"] = relationship("CourseTopic", back_populates="lessons")


class HomeworkPool(Base):
    __tablename__ = "homework_pool"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    topic_id: Mapped[int] = mapped_column(Integer, ForeignKey("course_topics.id", ondelete="CASCADE"), nullable=False, index=True)
    question_id: Mapped[int] = mapped_column(Integer, ForeignKey("questions.id", ondelete="CASCADE"), nullable=False, index=True)
    order_index: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    topic: Mapped["CourseTopic"] = relationship("CourseTopic", back_populates="homework_pool")


class HomeworkAttempt(Base):
    __tablename__ = "homework_attempts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    topic_id: Mapped[int] = mapped_column(Integer, ForeignKey("course_topics.id", ondelete="CASCADE"), nullable=False, index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC), server_default="now()")
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    score_correct: Mapped[int | None] = mapped_column(Integer, nullable=True)
    score_total: Mapped[int | None] = mapped_column(Integer, nullable=True)
    question_ids_used: Mapped[list] = mapped_column(JSON, default=list, server_default="[]")

    topic: Mapped["CourseTopic"] = relationship("CourseTopic", back_populates="homework_attempts")
    answers: Mapped[list["HomeworkAnswer"]] = relationship(
        "HomeworkAnswer", back_populates="attempt", cascade="all, delete-orphan"
    )


class HomeworkAnswer(Base):
    __tablename__ = "homework_answers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    attempt_id: Mapped[int] = mapped_column(Integer, ForeignKey("homework_attempts.id", ondelete="CASCADE"), nullable=False, index=True)
    question_id: Mapped[int] = mapped_column(Integer, ForeignKey("questions.id", ondelete="CASCADE"), nullable=False)
    user_answer: Mapped[str | None] = mapped_column(String(500), nullable=True)
    is_correct: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")

    attempt: Mapped["HomeworkAttempt"] = relationship("HomeworkAttempt", back_populates="answers")


class CourseEnrollment(Base):
    __tablename__ = "course_enrollments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    course_id: Mapped[int] = mapped_column(Integer, ForeignKey("courses.id", ondelete="CASCADE"), nullable=False, index=True)
    enrolled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC), server_default="now()")
    enrolled_by_admin_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    course: Mapped["Course"] = relationship("Course", back_populates="enrollments")

    __table_args__ = (
        __import__("sqlalchemy").UniqueConstraint("user_id", "course_id", name="uq_course_enrollment_user_course"),
    )
