"""Sessions for integration-owned tables (simulator records, webhook inbox, provider maps)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.database import get_async_engine


@asynccontextmanager
async def integrations_session() -> AsyncIterator[AsyncSession]:
    async with AsyncSession(get_async_engine()) as session:
        yield session
