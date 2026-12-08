"""Sessions for the ``crm`` schema.

Today the schema lives in the main database. Setting ``CRM_DATABASE_URL`` (a full
SQLAlchemy URL) moves every CRM read/write to another database without code changes,
which is why this module never joins or references ``b2c``/``legacy`` tables.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from functools import lru_cache

from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import get_settings
from app.core.database import build_async_engine, get_async_engine


@lru_cache
def crm_engine() -> AsyncEngine:
    settings = get_settings()
    if settings.crm_database_url:
        return build_async_engine(settings, url=settings.crm_database_url)
    return get_async_engine()


@asynccontextmanager
async def crm_session() -> AsyncIterator[AsyncSession]:
    """For activities, workers and scripts."""
    async with AsyncSession(crm_engine()) as session:
        yield session


async def get_crm_session() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency."""
    async with AsyncSession(crm_engine()) as session:
        yield session
