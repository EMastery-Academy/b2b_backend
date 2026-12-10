#!/usr/bin/env python3
"""Copy the B2B library's source tables into this database once (what the worker's `catalog`
module does every CATALOG_SYNC_INTERVAL_SECONDS). Prints rows per table.

    python scripts/sync_catalog.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlmodel.ext.asyncio.session import AsyncSession  # noqa: E402

from app.core.config import get_settings  # noqa: E402
from app.core.database import get_async_engine  # noqa: E402
from app.modules.catalog.infrastructure.database import (  # noqa: E402
    _sync_source_engine,
    sync_source_session,
    sync_source_url,
)
from app.modules.catalog.infrastructure.source_sync import sync_once  # noqa: E402


async def main() -> int:
    settings = get_settings()
    try:
        async with AsyncSession(get_async_engine()) as session, sync_source_session(settings) as source:
            result = await sync_once(session, source)
    finally:
        await get_async_engine().dispose()
        if sync_source_url(settings):
            await _sync_source_engine(sync_source_url(settings)).dispose()
    for name, rows in result.rows.items():
        print(f"{name:32} {rows:>7} rows")
    for name in result.skipped:
        print(f"{name:32} not in the source")
    print(f"{sum(result.rows.values())} rows in {len(result.rows)} tables")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
