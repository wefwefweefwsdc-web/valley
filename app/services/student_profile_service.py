from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import StudentProfile, User, UserRole


async def profile_completed(db: AsyncSession, user: User) -> bool:
    """Only students have to complete their profile (before their first test)."""
    if user.role != UserRole.STUDENT:
        return True
    completed_at = await db.scalar(
        select(StudentProfile.completed_at).where(StudentProfile.user_id == user.id)
    )
    return completed_at is not None
