"""Sessions for the catalog module.

- content: the B2B database (``catalog`` schema, curated showcase), the main engine.
- source: where the library's LMS mirror tables (``legacy`` schema, ``b2c.instructors``) are read.
  With ``CATALOG_SYNC_ENABLED`` (default) and a source configured, requests read the local copy in
  this database once the worker has copied every table (source_sync.py); until then, and with the
  sync off, they read ``LEGACY_DATABASE_URL`` (a read-only login on B2C's database).
  No source URL at all = the main database (a dev mirror).
- sync source: ``CATALOG_SOURCE_URL`` or else ``LEGACY_DATABASE_URL``, read by the sync only.
  Since 2026-12-21 that is B2C's PostgreSQL standby (``postgresql+psycopg://`` with the read-only
  ``b2b_catalog_reader`` login through PgBouncer); a SQL Server URL still works.
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from functools import lru_cache

from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import Settings, get_settings
from app.core.database import build_async_engine, get_async_engine

logger = logging.getLogger("app.catalog.database")

# Re-check a not-yet-complete copy at most this often (seconds); a complete copy stays chosen.
_RECHECK_SECONDS = 60.0
_copy_state: dict[str, float | bool] = {"ready": False, "checked_at": float("-inf")}


def _async_url(url: str) -> str:
    for plain, driver in (
        ("mssql+pyodbc://", "mssql+aioodbc://"),
        ("postgresql://", "postgresql+psycopg://"),
        ("postgres://", "postgresql+psycopg://"),
    ):
        if url.startswith(plain):
            return url.replace(plain, driver, 1)
    return url


@lru_cache
def source_engine() -> AsyncEngine:
    settings = get_settings()
    url = settings.legacy_database_url
    if not url:
        return get_async_engine()
    return build_async_engine(settings, url=_async_url(url))


def sync_source_url(settings: Settings) -> str | None:
    return settings.catalog_source_url or settings.legacy_database_url or None


@lru_cache
def _sync_source_engine(url: str) -> AsyncEngine:
    return build_async_engine(get_settings(), url=_async_url(url))


@asynccontextmanager
async def sync_source_session(settings: Settings) -> AsyncIterator[AsyncSession]:
    url = sync_source_url(settings)
    if not url:
        raise RuntimeError("No catalog source: set CATALOG_SOURCE_URL or LEGACY_DATABASE_URL.")
    async with AsyncSession(_sync_source_engine(url)) as session:
        yield session


async def use_local_copy(settings: Settings) -> bool:
    if not settings.catalog_sync_enabled or not sync_source_url(settings):
        return False
    if _copy_state["ready"]:
        return True
    now = time.monotonic()
    if now - float(_copy_state["checked_at"]) < _RECHECK_SECONDS:
        return False
    _copy_state["checked_at"] = now
    from app.modules.catalog.infrastructure.source_sync import copy_ready

    try:
        async with AsyncSession(get_async_engine()) as session:
            ready = await copy_ready(session)
    except Exception:  # noqa: BLE001 - fall back to the source rather than fail the request
        logger.exception("catalog_copy_check_failed")
        return False
    if ready:
        logger.info("catalog_reading_local_copy")
    _copy_state["ready"] = ready
    return ready


async def get_source_session() -> AsyncGenerator[AsyncSession, None]:
    engine = get_async_engine() if await use_local_copy(get_settings()) else source_engine()
    async with AsyncSession(engine) as session:
        yield session
