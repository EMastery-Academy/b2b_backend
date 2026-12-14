"""Integration events between modules (transactional outbox).

A module announces a fact with :func:`publish` inside its own unit of work; the outbox
dispatcher (``app/platform/outbox.py``, worker module ``outbox``) delivers it to every
subscriber at least once, with retries and a dead-letter state. Modules never import each
other's internals to react to something: they subscribe.

Subscriptions are declared per module in ``app/modules/<module>/subscriptions.py``::

    SUBSCRIPTIONS = {"sales.lead_created": ("app.modules.marketing.application.subscribers:on_lead_created",)}

Handlers are ``async def handler(event: IntegrationEvent) -> None`` and must be idempotent
(use ``event.key``): a crash after the handler ran but before the row was marked done
delivers the event again.
"""

from __future__ import annotations

import importlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any

from sqlalchemy import text
from sqlmodel.ext.asyncio.session import AsyncSession

# Modules that declare SUBSCRIPTIONS. Listed explicitly so a subscriber is never active by
# accident (same rule as the API router list).
SUBSCRIPTION_MODULES: tuple[str, ...] = (
    "app.modules.sales.subscriptions",
    "app.modules.marketing.subscriptions",
    "app.modules.hr.subscriptions",
    "app.platform.subscriptions",  # outbound webhooks (app/platform/webhooks.py)
)

Handler = Callable[["IntegrationEvent"], Awaitable[None]]


@dataclass(frozen=True)
class IntegrationEvent:
    name: str  # "<module>.<fact>", e.g. "sales.lead_created"
    key: str  # unique per fact, e.g. "lead:<uuid>:created" — the subscriber's idempotency key
    payload: dict[str, Any] = field(default_factory=dict)
    occurred_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def to_json(self) -> str:
        return json.dumps(self.payload, ensure_ascii=False, default=str)


@lru_cache
def subscriptions() -> dict[str, tuple[str, ...]]:
    merged: dict[str, list[str]] = {}
    for module_path in SUBSCRIPTION_MODULES:
        try:
            module = importlib.import_module(module_path)
        except ModuleNotFoundError as exc:
            if exc.name == module_path:
                continue
            raise
        for event_name, handlers in getattr(module, "SUBSCRIPTIONS", {}).items():
            merged.setdefault(event_name, []).extend(handlers)
    return {name: tuple(dict.fromkeys(handlers)) for name, handlers in merged.items()}


def subscribers_for(event_name: str) -> tuple[str, ...]:
    return subscriptions().get(event_name, ())


def resolve_handler(path: str) -> Handler:
    module_path, _, attribute = path.partition(":")
    return getattr(importlib.import_module(module_path), attribute)


async def publish(session: AsyncSession, event: IntegrationEvent) -> int:
    """Queue ``event`` for every subscriber in the caller's transaction (no commit).

    Returns the number of deliveries queued. Publishing the same ``key`` twice is a no-op
    per subscriber.
    """
    queued = 0
    for subscriber in subscribers_for(event.name):
        result = await session.execute(
            text(
                """
                IF NOT EXISTS (
                  SELECT 1 FROM platform.outbox WHERE event_key = :key AND subscriber = :subscriber
                )
                INSERT INTO platform.outbox (event_name, event_key, subscriber, payload_json, occurred_at)
                VALUES (:name, :key, :subscriber, :payload, :occurred_at)
                """
            ),
            {
                "name": event.name,
                "key": event.key,
                "subscriber": subscriber,
                "payload": event.to_json(),
                "occurred_at": event.occurred_at.replace(tzinfo=None),
            },
        )
        queued += max(result.rowcount or 0, 0)
    return queued


async def publish_now(event: IntegrationEvent) -> int:
    """Queue ``event`` in its own transaction on the platform database and commit.

    For callers whose own unit of work lives elsewhere (Temporal activities, the CRM schema
    on ``CRM_DATABASE_URL``): not atomic with their write, so they publish after it succeeded
    and rely on the event key to make a repeat a no-op.
    """
    if not subscribers_for(event.name):
        return 0
    from app.core.database import get_async_engine

    async with AsyncSession(get_async_engine()) as session:
        queued = await publish(session, event)
        await session.commit()
    return queued
