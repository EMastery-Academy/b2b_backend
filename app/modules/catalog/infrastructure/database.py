"""Sessions for the catalog module.

- content: the B2B database (``catalog`` schema, curated showcase), the main engine.
- source: the database holding the LMS mirror (``legacy`` schema, ``b2c.instructors``), read only.
  ``LEGACY_DATABASE_URL`` points at it in production (a read-only login on the B2C database);
  empty = the main database (a dev mirror).
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from functools import lru_cache

from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import get_settings
from app.core.database import build_async_engine, get_async_engine


@lru_cache
def source_engine() -> AsyncEngine:
    settings = get_settings()
    url = settings.legacy_database_url
    if not url:
        return get_async_engine()
    if url.startswith("mssql+pyodbc://"):
        url = url.replace("mssql+pyodbc://", "mssql+aioodbc://", 1)
    return build_async_engine(settings, url=url)


async def get_source_session() -> AsyncGenerator[AsyncSession, None]:
    async with AsyncSession(source_engine()) as session:
        yield session
