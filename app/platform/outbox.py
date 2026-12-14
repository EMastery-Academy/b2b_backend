"""Outbox dispatcher: delivers queued integration events to their subscribers.

Runs as the ``outbox`` background module of the unified worker. Several workers may run
it at once: rows are claimed with ``UPDLOCK, READPAST`` and a lease (``locked_until``), so
each delivery is attempted by one process at a time. Failures back off exponentially
(capped at one hour); after ``OUTBOX_MAX_ATTEMPTS`` the row becomes ``dead`` and is listed
on ``GET /admin/platform/outbox?status=dead`` until an admin retries it.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from sqlalchemy import text
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import Settings
from app.core.database import get_async_engine
from app.platform.events import Handler, IntegrationEvent, resolve_handler

logger = logging.getLogger(__name__)

LEASE_SECONDS = 120
MAX_BACKOFF_SECONDS = 3600


@dataclass(frozen=True)
class Delivery:
    outbox_id: int
    event_name: str
    event_key: str
    subscriber: str
    payload: dict[str, Any]
    occurred_at: datetime
    attempts: int

    def event(self) -> IntegrationEvent:
        occurred = self.occurred_at if self.occurred_at.tzinfo else self.occurred_at.replace(tzinfo=UTC)
        return IntegrationEvent(self.event_name, self.event_key, self.payload, occurred)


class OutboxStore(Protocol):
    async def claim(self, limit: int) -> list[Delivery]: ...
    async def mark_done(self, outbox_id: int) -> None: ...
    async def mark_failed(self, outbox_id: int, *, error: str, retry_in_seconds: int | None) -> None: ...


def backoff_seconds(attempts: int) -> int:
    """5 s, 10 s, 20 s … capped at an hour."""
    return min(MAX_BACKOFF_SECONDS, 5 * 2 ** max(attempts - 1, 0))


class OutboxDispatcher:
    def __init__(self, store: OutboxStore, *, max_attempts: int, resolver=resolve_handler) -> None:
        self._store = store
        self._max_attempts = max_attempts
        self._resolve = resolver
        self._handlers: dict[str, Handler] = {}

    def _handler(self, path: str) -> Handler:
        if path not in self._handlers:
            self._handlers[path] = self._resolve(path)
        return self._handlers[path]

    async def run_once(self, limit: int) -> int:
        """Deliver one batch; returns how many rows were claimed."""
        deliveries = await self._store.claim(limit)
        for delivery in deliveries:
            await self._deliver(delivery)
        return len(deliveries)

    async def _deliver(self, delivery: Delivery) -> None:
        try:
            await self._handler(delivery.subscriber)(delivery.event())
        except Exception as exc:
            final = delivery.attempts >= self._max_attempts
            logger.warning(
                "outbox_delivery_failed",
                extra={
                    "event_name": delivery.event_name,
                    "event_key": delivery.event_key,
                    "subscriber": delivery.subscriber,
                    "attempts": delivery.attempts,
                    "dead": final,
                },
                exc_info=True,
            )
            await self._store.mark_failed(
                delivery.outbox_id,
                error=f"{type(exc).__name__}: {exc}"[:2000],
                retry_in_seconds=None if final else backoff_seconds(delivery.attempts),
            )
            return
        await self._store.mark_done(delivery.outbox_id)


class SQLOutboxStore:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def claim(self, limit: int) -> list[Delivery]:
        result = await self._session.execute(
            text(
                f"""
                UPDATE TOP (:limit) platform.outbox WITH (UPDLOCK, READPAST, ROWLOCK)
                SET attempts = attempts + 1,
                    locked_until = DATEADD(SECOND, {LEASE_SECONDS}, SYSUTCDATETIME())
                OUTPUT inserted.outbox_id, inserted.event_name, inserted.event_key, inserted.subscriber,
                       inserted.payload_json, inserted.occurred_at, inserted.attempts
                WHERE status = 'pending'
                  AND available_at <= SYSUTCDATETIME()
                  AND (locked_until IS NULL OR locked_until < SYSUTCDATETIME())
                """
            ),
            {"limit": limit},
        )
        rows = result.mappings().all()
        await self._session.commit()
        return [
            Delivery(
                outbox_id=int(row["outbox_id"]),
                event_name=row["event_name"],
                event_key=row["event_key"],
                subscriber=row["subscriber"],
                payload=json.loads(row["payload_json"] or "{}"),
                occurred_at=row["occurred_at"],
                attempts=int(row["attempts"]),
            )
            for row in sorted(rows, key=lambda r: r["outbox_id"])
        ]

    async def mark_done(self, outbox_id: int) -> None:
        await self._session.execute(
            text(
                """
                UPDATE platform.outbox
                SET status = 'done', processed_at = SYSUTCDATETIME(), locked_until = NULL, last_error = NULL
                WHERE outbox_id = :id
                """
            ),
            {"id": outbox_id},
        )
        await self._session.commit()

    async def mark_failed(self, outbox_id: int, *, error: str, retry_in_seconds: int | None) -> None:
        if retry_in_seconds is None:
            sql = """
                UPDATE platform.outbox SET status = 'dead', locked_until = NULL, last_error = :error
                WHERE outbox_id = :id
            """
            params: dict[str, Any] = {"id": outbox_id, "error": error}
        else:
            sql = """
                UPDATE platform.outbox
                SET locked_until = NULL, last_error = :error,
                    available_at = DATEADD(SECOND, :delay, SYSUTCDATETIME())
                WHERE outbox_id = :id
            """
            params = {"id": outbox_id, "error": error, "delay": retry_in_seconds}
        await self._session.execute(text(sql), params)
        await self._session.commit()


async def requeue(session: AsyncSession, outbox_id: int) -> bool:
    """Deliver a dead (or waiting) row again now, with a fresh attempt budget. False when no such row."""
    result = await session.execute(
        text(
            """
            UPDATE platform.outbox
            SET status = 'pending', attempts = 0, available_at = SYSUTCDATETIME(), locked_until = NULL
            WHERE outbox_id = :id AND status IN ('dead', 'pending')
            """
        ),
        {"id": outbox_id},
    )
    await session.commit()
    return bool(result.rowcount)


async def run_outbox_dispatcher(settings: Settings, stop: asyncio.Event) -> None:
    """Background loop for the unified worker."""
    logger.info("outbox_dispatcher_started", extra={"poll_seconds": settings.outbox_poll_seconds})
    while not stop.is_set():
        claimed = 0
        try:
            async with AsyncSession(get_async_engine()) as session:
                dispatcher = OutboxDispatcher(SQLOutboxStore(session), max_attempts=settings.outbox_max_attempts)
                claimed = await dispatcher.run_once(settings.outbox_batch_size)
        except Exception:
            logger.exception("outbox_dispatch_failed")
        if claimed >= settings.outbox_batch_size:
            continue  # backlog: next batch at once
        try:
            await asyncio.wait_for(stop.wait(), timeout=settings.outbox_poll_seconds)
        except TimeoutError:
            pass
