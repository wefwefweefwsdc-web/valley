"""The student's own "Complete your profile" form (family phones, goals, universities)."""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.exceptions import RequestValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import ActiveUser
from app.models import StudentProfile, User
from app.schemas.student_profile import StudentProfileResponse, StudentProfileUpdate

router = APIRouter(prefix="/profile", tags=["Student Profile"])


def _response(user: User, profile: StudentProfile | None) -> StudentProfileResponse:
    if profile is None:
        return StudentProfileResponse(phone=user.phone)
    return StudentProfileResponse.model_validate(profile).model_copy(
        update={"phone": user.phone, "is_complete": profile.completed_at is not None}
    )


@router.get("", response_model=StudentProfileResponse)
async def get_my_profile(
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    profile = await db.scalar(
        select(StudentProfile).where(StudentProfile.user_id == current_user.id)
    )
    return _response(current_user, profile)


@router.put("", response_model=StudentProfileResponse)
async def save_my_profile(
    data: StudentProfileUpdate,
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Save the whole form; the first successful save marks the profile complete."""
    if data.phone is None and not current_user.phone:
        raise RequestValidationError(
            [
                {
                    "type": "missing",
                    "loc": ("body", "phone"),
                    "msg": "Enter your phone number",
                    "input": None,
                }
            ]
        )
    if data.phone:
        current_user.phone = data.phone

    profile = await db.scalar(
        select(StudentProfile).where(StudentProfile.user_id == current_user.id)
    )
    if profile is None:
        profile = StudentProfile(user_id=current_user.id)
        db.add(profile)

    for field, value in data.model_dump(exclude={"phone"}).items():
        setattr(profile, field, value)
    profile.completed_at = profile.completed_at or datetime.now(UTC)
    profile.updated_by_id = current_user.id
    await db.flush()

    return _response(current_user, profile)
