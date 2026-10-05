"""
A student's onboarding answers (family phones, goals) plus the marketing team's notes.

One row per user, created by the student's "Complete your profile" step or by the
marketing team. A student without `completed_at` can't start a test.
"""

from datetime import datetime
from typing import TYPE_CHECKING, Literal, get_args

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.base import TimestampMixin

if TYPE_CHECKING:
    from app.models.user import User

MarketingStatus = Literal["new", "contacted", "interested", "enrolled", "not_interested"]
LeadSource = Literal["instagram", "telegram", "friend", "school", "other"]
MARKETING_STATUSES: tuple[str, ...] = get_args(MarketingStatus)  # funnel order


class StudentProfile(Base, TimestampMixin):
    __tablename__ = "student_profiles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), unique=True, index=True, nullable=False
    )

    father_phone: Mapped[str | None] = mapped_column(String(32), nullable=True)
    mother_phone: Mapped[str | None] = mapped_column(String(32), nullable=True)

    goal: Mapped[str | None] = mapped_column(Text, nullable=True)
    target_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    university_preferences: Mapped[list[str]] = mapped_column(
        JSON, default=list, server_default=text("'[]'"), nullable=False
    )
    parents_goals: Mapped[str | None] = mapped_column(Text, nullable=True)

    lead_source: Mapped[str | None] = mapped_column(String(20), nullable=True)
    marketing_status: Mapped[str] = mapped_column(
        String(20), default="new", server_default="new", nullable=False, index=True
    )
    marketing_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_contacted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_by_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    user: Mapped["User"] = relationship(foreign_keys=[user_id])
    updated_by: Mapped["User | None"] = relationship(foreign_keys=[updated_by_id])
