import asyncio
from typing import Annotated, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.database import get_db
from app.core.deps import (
    PRIVILEGED_ROLES,
    ActiveUser,
    AdminUser,
    can_view_pii,
    is_super_admin,
)
from app.core.security import hash_password
from app.models import Subscription, User, UserRole
from app.schemas import (
    MeResponse,
    UserAdminUpdate,
    UserCreate,
    UserResponse,
    UserUpdate,
    UserWithSubscription,
)
from app.schemas.base import PaginatedResponse
from app.services.email_service import send_broadcast_email
from app.services.student_profile_service import profile_completed


class BroadcastRequest(BaseModel):
    subject: str = Field(max_length=200)
    body: str = Field(max_length=20000)

router = APIRouter(prefix="/users", tags=["Users"])

PRIVILEGED_ONLY = "Only the super admin can manage admin and marketing accounts"


class UserListResponse(PaginatedResponse):
    items: list[UserResponse]


UserOut = TypeVar("UserOut", bound=UserResponse)


def _hide_phone(viewer: User, data: UserOut) -> UserOut:
    """Phone numbers are personal data: only marketing and the super admin see other people's."""
    if data.id != viewer.id and not can_view_pii(viewer):
        data.phone = None
    return data


async def _me(db: AsyncSession, user_id: int) -> MeResponse:
    result = await db.execute(
        select(User)
        .options(selectinload(User.subscription))
        .where(User.id == user_id)
    )
    user = result.scalar_one()
    return MeResponse(
        **UserWithSubscription.model_validate(user).model_dump(),
        profile_completed=await profile_completed(db, user),
    )


async def _ensure_not_last_super_admin(db: AsyncSession, user: User) -> None:
    # Lock every active super admin row (target included, in id order) so two super admins
    # demoting each other at once serialize instead of both passing the check. Postgres
    # rejects FOR UPDATE with aggregates, hence counting in Python. SQLite ignores the lock.
    ids = (
        await db.scalars(
            select(User.id)
            .where(User.role == UserRole.SUPER_ADMIN, User.is_active == True)  # noqa: E712
            .order_by(User.id)
            .with_for_update()
        )
    ).all()
    if not [i for i in ids if i != user.id]:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This is the last active super admin. Make another user super admin first.",
        )


@router.get("/me", response_model=MeResponse)
async def get_my_profile(
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Get current user's profile with subscription info."""
    return await _me(db, current_user.id)


@router.patch("/me", response_model=MeResponse)
async def update_my_profile(
    data: UserUpdate,
    current_user: ActiveUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Update current user's profile."""
    update_data = data.model_dump(exclude_unset=True)

    for field, value in update_data.items():
        setattr(current_user, field, value)

    return await _me(db, current_user.id)


# === Admin endpoints ===


@router.get("", response_model=UserListResponse)
async def list_users(
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    search: str | None = None,
    role: UserRole | None = None,
    is_active: bool | None = None,
):
    """List all users (admin only)."""
    query = select(User)

    # Apply filters
    if search:
        search_pattern = f"%{search}%"
        query = query.where(
            (User.email.ilike(search_pattern)) | (User.full_name.ilike(search_pattern))
        )

    if role:
        query = query.where(User.role == role)

    if is_active is not None:
        query = query.where(User.is_active == is_active)

    # Get total count
    count_query = select(func.count()).select_from(query.subquery())
    total = (await db.execute(count_query)).scalar() or 0

    # Apply pagination
    query = query.offset((page - 1) * page_size).limit(page_size)
    query = query.order_by(User.created_at.desc())

    result = await db.execute(query)
    users = result.scalars().all()

    return UserListResponse(
        items=[_hide_phone(admin, UserResponse.model_validate(u)) for u in users],
        total=total,
        page=page,
        page_size=page_size,
        total_pages=(total + page_size - 1) // page_size,
    )


@router.get("/{user_id}", response_model=UserWithSubscription)
async def get_user(
    user_id: int,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Get a specific user by ID (admin only)."""
    result = await db.execute(
        select(User).options(selectinload(User.subscription)).where(User.id == user_id)
    )
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    return _hide_phone(admin, UserWithSubscription.model_validate(user))


@router.post("", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
async def create_user(
    data: UserCreate,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Create a new user (admin only)."""
    if data.role in PRIVILEGED_ROLES and not is_super_admin(admin):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=PRIVILEGED_ONLY)

    # Check if email exists
    result = await db.execute(select(User).where(User.email == data.email))
    if result.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email already registered",
        )

    user = User(
        email=data.email,
        password_hash=hash_password(data.password),
        full_name=data.full_name,
        phone=data.phone,
        avatar_url=data.avatar_url,
        role=data.role,
        is_active=data.is_active,
        is_verified=data.is_verified,
    )
    db.add(user)
    await db.flush()

    # Create default subscription
    subscription = Subscription(user_id=user.id)
    db.add(subscription)

    return _hide_phone(admin, UserResponse.model_validate(user))


@router.patch("/{user_id}", response_model=UserResponse)
async def update_user(
    user_id: int,
    data: UserAdminUpdate,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Update a user (admin only)."""
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    update_data = data.model_dump(exclude_unset=True)

    # Non-null columns: an explicit null leaves them as they are
    for key in ("email", "role", "is_active", "is_verified"):
        if key in update_data and update_data[key] is None:
            del update_data[key]

    new_role = UserRole(update_data.get("role", user.role))
    if (user.role in PRIVILEGED_ROLES or new_role in PRIVILEGED_ROLES) and not is_super_admin(
        admin
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=PRIVILEGED_ONLY)

    loses_super_admin = new_role != UserRole.SUPER_ADMIN or update_data.get("is_active") is False
    if user.role == UserRole.SUPER_ADMIN and user.is_active and loses_super_admin:
        await _ensure_not_last_super_admin(db, user)

    if "role" in update_data:
        update_data["role"] = new_role
    for field, value in update_data.items():
        setattr(user, field, value)

    return _hide_phone(admin, UserResponse.model_validate(user))


@router.delete("/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_user(
    user_id: int,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Delete a user (admin only). This is a soft delete - sets is_active to False."""
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    if user.id == admin.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot delete your own account",
        )

    if user.role in PRIVILEGED_ROLES and not is_super_admin(admin):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=PRIVILEGED_ONLY)

    if user.role == UserRole.SUPER_ADMIN and user.is_active:
        await _ensure_not_last_super_admin(db, user)

    user.is_active = False


@router.post("/broadcast")
async def broadcast_email(
    data: BroadcastRequest,
    admin: AdminUser,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    """Send an email broadcast to all active users (admin only)."""
    result = await db.execute(select(User).where(User.is_active == True))
    users = result.scalars().all()

    html_body = data.body.replace("\n", "<br>")

    tasks = [send_broadcast_email(u.email, data.subject, html_body) for u in users]
    await asyncio.gather(*tasks, return_exceptions=True)

    return {"message": f"Broadcast sent to {len(users)} user(s)"}
