from sqlalchemy import ForeignKey, Integer, JSON, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.base import TimestampMixin


class VocabLevel(Base, TimestampMixin):
    """A user-created vocabulary word list ("level")."""

    __tablename__ = "vocab_levels"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str | None] = mapped_column(String(500), nullable=True)

    words: Mapped[list["VocabWord"]] = relationship(
        "VocabWord", back_populates="level", cascade="all, delete-orphan",
        order_by="VocabWord.created_at",
    )
    quiz_attempts: Mapped[list["VocabQuizAttempt"]] = relationship(
        "VocabQuizAttempt", back_populates="level", cascade="all, delete-orphan",
        order_by="VocabQuizAttempt.created_at.desc()",
    )


class VocabWord(Base, TimestampMixin):
    """A single word within a user-created vocabulary level."""

    __tablename__ = "vocab_words"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    level_id: Mapped[int] = mapped_column(Integer, ForeignKey("vocab_levels.id", ondelete="CASCADE"), nullable=False, index=True)
    word: Mapped[str] = mapped_column(String(100), nullable=False)
    definition: Mapped[str] = mapped_column(Text, nullable=False)
    synonym: Mapped[str | None] = mapped_column(String(200), nullable=True)
    antonym: Mapped[str | None] = mapped_column(String(200), nullable=True)
    example_sentence: Mapped[str | None] = mapped_column(Text, nullable=True)
    # AI-generated short passage using the word, and the correct contextual synonym
    # for it — cached at word-creation time so quizzes never need a live AI call.
    context_passage: Mapped[str | None] = mapped_column(Text, nullable=True)
    context_answer: Mapped[str | None] = mapped_column(String(200), nullable=True)

    level: Mapped["VocabLevel"] = relationship("VocabLevel", back_populates="words")


class VocabQuizAttempt(Base, TimestampMixin):
    """A completed quiz attempt on a vocabulary level (history record only)."""

    __tablename__ = "vocab_quiz_attempts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    level_id: Mapped[int] = mapped_column(Integer, ForeignKey("vocab_levels.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    score: Mapped[int] = mapped_column(Integer, nullable=False)
    total: Mapped[int] = mapped_column(Integer, nullable=False)
    results: Mapped[list] = mapped_column(JSON, nullable=False, default=list, server_default="[]")

    level: Mapped["VocabLevel"] = relationship("VocabLevel", back_populates="quiz_attempts")
