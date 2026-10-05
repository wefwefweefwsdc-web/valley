from sqlalchemy import JSON, Boolean, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.codes import random_code
from app.models.base import Base, TimestampMixin


def _gen_code() -> str:
    # Fallback only: the endpoints pick a code no mock or poll uses
    return random_code()


class Poll(Base, TimestampMixin):
    __tablename__ = "polls"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    access_code: Mapped[str] = mapped_column(String(10), unique=True, index=True, default=_gen_code)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    time_limit_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_by_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"))

    questions: Mapped[list["PollQuestion"]] = relationship(
        "PollQuestion", back_populates="poll", cascade="all, delete-orphan",
        order_by="PollQuestion.order_index"
    )
    attempts: Mapped[list["PollAttempt"]] = relationship(
        "PollAttempt", back_populates="poll", cascade="all, delete-orphan"
    )
    created_by: Mapped["app.models.user.User"] = relationship("User", foreign_keys=[created_by_id])


class PollQuestion(Base, TimestampMixin):
    __tablename__ = "poll_questions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    poll_id: Mapped[int] = mapped_column(Integer, ForeignKey("polls.id", ondelete="CASCADE"))
    order_index: Mapped[int] = mapped_column(Integer, default=0)
    question_text: Mapped[str] = mapped_column(Text)
    # options: [{"id": "A", "text": "..."}, ...] — null means open-ended text answer
    options: Mapped[list | None] = mapped_column(JSON, nullable=True)
    correct_answer: Mapped[str | None] = mapped_column(String(10), nullable=True)
    explanation: Mapped[str | None] = mapped_column(Text, nullable=True)

    poll: Mapped[Poll] = relationship("Poll", back_populates="questions")
    answers: Mapped[list["PollAnswer"]] = relationship(
        "PollAnswer", back_populates="question", cascade="all, delete-orphan"
    )


class PollAttempt(Base, TimestampMixin):
    __tablename__ = "poll_attempts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    poll_id: Mapped[int] = mapped_column(Integer, ForeignKey("polls.id", ondelete="CASCADE"))
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"))
    is_completed: Mapped[bool] = mapped_column(Boolean, default=False)

    poll: Mapped[Poll] = relationship("Poll", back_populates="attempts")
    user: Mapped["app.models.user.User"] = relationship("User", foreign_keys=[user_id])
    answers: Mapped[list["PollAnswer"]] = relationship(
        "PollAnswer", back_populates="attempt", cascade="all, delete-orphan"
    )


class PollAnswer(Base, TimestampMixin):
    __tablename__ = "poll_answers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    attempt_id: Mapped[int] = mapped_column(Integer, ForeignKey("poll_attempts.id", ondelete="CASCADE"))
    question_id: Mapped[int] = mapped_column(Integer, ForeignKey("poll_questions.id", ondelete="CASCADE"))
    answer: Mapped[str] = mapped_column(Text)

    attempt: Mapped[PollAttempt] = relationship("PollAttempt", back_populates="answers")
    question: Mapped[PollQuestion] = relationship("PollQuestion", back_populates="answers")
