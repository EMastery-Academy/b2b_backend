"""Sessions for the marketing tables.

They live in the ``crm`` schema until the cutover (``crm.marketing_*`` copied from the B2C
backend as they are); ``CRM_DATABASE_URL`` moves them with the rest of that schema.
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
def marketing_engine() -> AsyncEngine:
    settings = get_settings()
    if settings.crm_database_url:
        return build_async_engine(settings, url=settings.crm_database_url)
    return get_async_engine()


@asynccontextmanager
async def marketing_session() -> AsyncIterator[AsyncSession]:
    """For activities, workers and subscribers."""
    async with AsyncSession(marketing_engine()) as session:
        yield session


async def get_marketing_session() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency."""
    async with AsyncSession(marketing_engine()) as session:
        yield session
