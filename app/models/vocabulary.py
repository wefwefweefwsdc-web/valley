from datetime import UTC, datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, JSON, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.base import TimestampMixin


class VocabularyBook(Base, TimestampMixin):
    __tablename__ = "vocabulary_books"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    cover_color: Mapped[str] = mapped_column(String(20), default="#4F46E5", server_default="#4F46E5")
    order_index: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    is_published: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")

    sets: Mapped[list["VocabularySet"]] = relationship(
        "VocabularySet", back_populates="book", cascade="all, delete-orphan",
        order_by="VocabularySet.order_index"
    )


class VocabularySet(Base, TimestampMixin):
    __tablename__ = "vocabulary_sets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    book_id: Mapped[int] = mapped_column(Integer, ForeignKey("vocabulary_books.id", ondelete="CASCADE"), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    order_index: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    book: Mapped["VocabularyBook"] = relationship("VocabularyBook", back_populates="sets")
    words: Mapped[list["VocabularyWord"]] = relationship(
        "VocabularyWord", back_populates="set", cascade="all, delete-orphan",
        order_by="VocabularyWord.order_index"
    )
    progress_records: Mapped[list["VocabularyProgress"]] = relationship(
        "VocabularyProgress", back_populates="set", cascade="all, delete-orphan"
    )


class VocabularyWord(Base):
    __tablename__ = "vocabulary_words"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    set_id: Mapped[int] = mapped_column(Integer, ForeignKey("vocabulary_sets.id", ondelete="CASCADE"), nullable=False, index=True)
    word: Mapped[str] = mapped_column(String(255), nullable=False)
    definition: Mapped[str] = mapped_column(Text, nullable=False)
    example_sentence: Mapped[str | None] = mapped_column(Text, nullable=True)
    part_of_speech: Mapped[str | None] = mapped_column(String(50), nullable=True)
    order_index: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    set: Mapped["VocabularySet"] = relationship("VocabularySet", back_populates="words")


class VocabularyProgress(Base):
    __tablename__ = "vocabulary_progress"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    set_id: Mapped[int] = mapped_column(Integer, ForeignKey("vocabulary_sets.id", ondelete="CASCADE"), nullable=False, index=True)
    words_mastered: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}")
    last_studied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    set: Mapped["VocabularySet"] = relationship("VocabularySet", back_populates="progress_records")

    __table_args__ = (
        __import__("sqlalchemy").UniqueConstraint("user_id", "set_id", name="uq_vocab_progress_user_set"),
    )
