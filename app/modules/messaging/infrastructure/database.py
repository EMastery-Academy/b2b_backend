"""Sessions for messaging's tables (``crm.email_documents*``).

They live in the ``crm`` schema with the rest of the B2B data; ``CRM_DATABASE_URL`` moves them too.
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
def messaging_engine() -> AsyncEngine:
    settings = get_settings()
    if settings.crm_database_url:
        return build_async_engine(settings, url=settings.crm_database_url)
    return get_async_engine()


@asynccontextmanager
async def messaging_session() -> AsyncIterator[AsyncSession]:
    """For activities and workers."""
    async with AsyncSession(messaging_engine()) as session:
        yield session


async def get_messaging_session() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency."""
    async with AsyncSession(messaging_engine()) as session:
        yield session
