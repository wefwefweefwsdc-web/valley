import ssl
from collections.abc import AsyncGenerator
from typing import Annotated
from urllib.parse import parse_qs, urlparse, urlunparse, urlencode

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.core.config import settings


def get_ssl_connect_args(database_url: str) -> tuple[dict, list[str]]:
    """Return (connect_args, params_to_strip) for asyncpg SSL if sslmode=require is in the URL.

    DigitalOcean managed databases require SSL but their certs are self-signed,
    so we use CERT_NONE (equivalent to psql sslmode=require).

    Returns:
        connect_args: dict to pass to create_async_engine
        strip_params: list of query param keys to remove from the URL
    """
    parsed = urlparse(database_url)
    query_params = parse_qs(parsed.query)

    if "sslmode" in query_params:
        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE
        return {"ssl": ssl_ctx}, ["sslmode"]

    return {}, []


def clean_db_url(url: str, strip_params: list[str]) -> str:
    """Remove specified query parameters from a database URL."""
    if not strip_params:
        return url
    parsed = urlparse(url)
    query_params = parse_qs(parsed.query)
    for param in strip_params:
        query_params.pop(param, None)
    # Rebuild with remaining params (doseq=True for multi-value params)
    new_query = urlencode(query_params, doseq=True)
    return urlunparse(parsed._replace(query=new_query))


connect_args, strip_params = get_ssl_connect_args(settings.database_url)
db_url = clean_db_url(settings.database_url, strip_params)

engine = create_async_engine(
    db_url,
    echo=settings.debug,
    pool_size=settings.db_pool_size,
    max_overflow=settings.db_max_overflow,
    pool_pre_ping=True,
    connect_args=connect_args,
)

async_session_maker = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)


class Base(DeclarativeBase):
    pass


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with async_session_maker() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


DatabaseSession = Annotated[AsyncSession, Depends(get_db)]
