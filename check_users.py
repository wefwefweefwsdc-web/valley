import asyncio
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy import text

async def run():
    engine = create_async_engine("postgresql+asyncpg://postgres:postgres@localhost:5433/sat_platform")
    async with engine.connect() as conn:
        result = await conn.execute(text("SELECT id, email, role, is_active FROM users ORDER BY id LIMIT 10"))
        rows = result.fetchall()
        if not rows:
            print("NO USERS IN DATABASE")
        for r in rows:
            print(r)

asyncio.run(run())
