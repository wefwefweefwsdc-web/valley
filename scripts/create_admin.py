"""Create or promote the owner (super admin). Run with: python scripts/create_admin.py"""
import asyncio
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy import select

from app.core.config import settings
from app.core.security import hash_password
import app.models  # noqa: F401 — registers all ORM relationships
import app.models.ocr  # noqa: F401 — registers OCRJob relationship
from app.models.user import User, Subscription
from app.models.enums import SubscriptionPlan, SubscriptionStatus, UserRole


async def create_admin(email: str, password: str, full_name: str):
    engine = create_async_engine(settings.database_url)
    async_session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with async_session() as db:
        result = await db.execute(select(User).where(User.email == email))
        existing = result.scalar_one_or_none()
        if existing:
            existing.role = UserRole.SUPER_ADMIN
            existing.password_hash = hash_password(password)
            await db.commit()
            print(f"Updated existing user {email} to super admin.")
            return

        user = User(
            email=email,
            password_hash=hash_password(password),
            full_name=full_name,
            role=UserRole.SUPER_ADMIN,
            is_active=True,
        )
        db.add(user)
        await db.flush()

        sub = Subscription(
            user_id=user.id,
            plan=SubscriptionPlan.FREE,
            status=SubscriptionStatus.ACTIVE,
        )
        db.add(sub)
        await db.commit()
        print(f"Super admin created: {email}")

    await engine.dispose()


if __name__ == "__main__":
    if len(sys.argv) != 4:
        print('Usage: python scripts/create_admin.py <email> <password> "<full name>"')
        sys.exit(1)
    asyncio.run(create_admin(sys.argv[1], sys.argv[2], sys.argv[3]))
