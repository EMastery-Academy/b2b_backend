"""Catalog worker loop: keeps the local copy of the library's source tables fresh.

    python -m app.worker --modules catalog     # inside the unified worker
"""

from __future__ import annotations

import asyncio
import logging

from app.core.config import Settings, get_settings

logger = logging.getLogger("app.catalog.worker")


async def run_catalog_sync(settings: Settings, stop: asyncio.Event) -> None:
    """Copy the source tables now, then every CATALOG_SYNC_INTERVAL_SECONDS."""
    from sqlmodel.ext.asyncio.session import AsyncSession

    from app.core.database import get_async_engine
    from app.modules.catalog.infrastructure.database import (
        sync_source_session,
        sync_source_url,
    )
    from app.modules.catalog.infrastructure.source_sync import sync_once

    logger.info("catalog_sync_started")
    while not stop.is_set():
        current = get_settings()
        if current.catalog_sync_enabled and sync_source_url(current):
            started = asyncio.get_running_loop().time()
            try:
                async with AsyncSession(get_async_engine()) as session, sync_source_session(current) as source:
                    result = await sync_once(session, source)
                logger.info(
                    "catalog_sync_pass",
                    extra={
                        "rows": sum(result.rows.values()),
                        "tables": len(result.rows),
                        "skipped": result.skipped,
                        "seconds": round(asyncio.get_running_loop().time() - started, 1),
                    },
                )
            except Exception:  # noqa: BLE001 - keep the last copy; try again next interval
                logger.exception("catalog_sync_failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=current.catalog_sync_interval_seconds)
        except TimeoutError:
            pass
    logger.info("catalog_sync_stopped")
