"""Make the ADMIN_EMAIL user the owner (super admin), from ADMIN_EMAIL / ADMIN_PASSWORD.

Runs only while there is no ACTIVE super admin. Creates the account on an empty
database. If the ADMIN_EMAIL account already exists it is promoted (and re-activated)
only when its password matches ADMIN_PASSWORD, or when it is already an admin/super
admin that is still active — so someone who merely registered the owner's email
cannot become super admin. Idempotent and non-fatal: exits 0 when there is nothing
to do, so it is safe to run on every container boot. It never overwrites an existing
user's password — rotate that in the app, not here.
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.core.security import hash_password, verify_password
import app.models  # noqa: F401 — registers all ORM relationships
import app.models.ocr  # noqa: F401
from app.models.user import Subscription, User
from app.models.enums import SubscriptionPlan, SubscriptionStatus, UserRole


async def bootstrap(db: AsyncSession, email: str, password: str, full_name: str) -> str:
    """Create or promote the owner account; returns what happened. Commits on change."""
    super_admins = await db.scalar(
        select(func.count())
        .select_from(User)
        .where(User.role == UserRole.SUPER_ADMIN, User.is_active == True)  # noqa: E712
    )
    if super_admins:
        return f"{super_admins} active super admin(s) already exist — skipping."

    user = await db.scalar(select(User).where(User.email == email))
    if user:
        try:
            knows_secret = verify_password(password, user.password_hash)
        except ValueError:  # not a bcrypt hash (e.g. a placeholder)
            knows_secret = False
        trusted_admin = user.is_active and user.role in (UserRole.ADMIN, UserRole.SUPER_ADMIN)
        if not (knows_secret or trusted_admin):
            return (
                f"{email} exists as {user.role.value}"
                f"{'' if user.is_active else ' (inactive)'}; not promoting because its "
                "password does not match ADMIN_PASSWORD. Use scripts/create_admin.py."
            )
        user.role = UserRole.SUPER_ADMIN
        user.is_active = True
        await db.commit()
        return f"Promoted {email} to super admin"

    user = User(
        email=email,
        password_hash=hash_password(password),
        full_name=full_name,
        role=UserRole.SUPER_ADMIN,
        is_active=True,
    )
    db.add(user)
    await db.flush()
    db.add(
        Subscription(
            user_id=user.id,
            plan=SubscriptionPlan.FREE,
            status=SubscriptionStatus.ACTIVE,
        )
    )
    await db.commit()
    return f"Created super admin: {email}"


async def main() -> None:
    email = os.getenv("ADMIN_EMAIL", "").strip()
    password = os.getenv("ADMIN_PASSWORD", "").strip()
    full_name = os.getenv("ADMIN_NAME", "SAT VALLEY Admin").strip()

    if not email or not password:
        print("[BOOTSTRAP] ADMIN_EMAIL/ADMIN_PASSWORD not set — skipping.")
        return

    engine = create_async_engine(settings.database_url)
    async_session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with async_session() as db:
            print(f"[BOOTSTRAP] {await bootstrap(db, email, password, full_name)}")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
