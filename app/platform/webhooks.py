"""Outbound webhooks: signed POSTs of integration events to URLs partners subscribe.

A subscription names a URL and the events it wants (``["*"]`` for all of :data:`OUTBOUND_EVENTS`).
Every outbound event is an outbox subscription of :func:`deliver` (``app/platform/subscriptions.py``),
so delivery inherits the outbox's retries, back-off and dead letters. :func:`deliver` sends to every
matching subscription and records one ``platform.webhook_deliveries`` row per (subscription, event
key); a delivery already ``done`` is skipped when the outbox retries the event for another URL.

Signing (same shape as Stripe's, so receivers can reuse a verifier)::

    X-Mastery-Event:      sales.milestone
    X-Mastery-Delivery:   <event key>
    X-Mastery-Timestamp:  <unix seconds>
    X-Mastery-Signature:  sha256=<hex HMAC-SHA256(secret, f"{timestamp}.{raw body}")>

The secret is never stored. It is HMAC(WEBHOOKS_SIGNING_KEY or IDENTITY_JWT_SECRET,
"<subscription id>:<secret_version>"), shown once on create and on rotate.

URLs must be https (http only for localhost outside production) and may not point at private,
loopback or link-local addresses, checked when saved and again before each send.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import socket
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import text
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import Settings, get_settings
from app.platform.events import IntegrationEvent

logger = logging.getLogger(__name__)

SUBSCRIBER = "app.platform.webhooks:deliver"
TEST_EVENT = "webhooks.test"

# Integration events partners may subscribe to, with what they mean.
OUTBOUND_EVENTS: dict[str, str] = {
    "sales.milestone": "A lead or deal reached a journey milestone (stage change, meeting, won/lost)",
    "sales.form_submitted": "A landing-page form was submitted",
    "sales.contact_snapshot": "A Sales Academy contact's details changed",
    "sales.company_page_linked": "A company offer or onboarding page was created for a deal",
    "sales.company_page_viewed": "Someone opened a company page",
    "marketing.sales_signal": "A marketing signal asked the rep to act (high intent, re-engaged …)",
    "marketing.unsubscribed": "A contact unsubscribed from B2B emails",
}

MAX_SUBSCRIPTIONS = 50


class WebhookError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code  # invalid_input | not_found | unavailable


# ------------------------------------------------------------------ rules


def signing_secret(settings: Settings, subscription_id: UUID | str, version: int) -> str:
    key = (settings.webhooks_signing_key or settings.identity_jwt_secret or "").encode()
    if not key:
        raise WebhookError("unavailable", "Set WEBHOOKS_SIGNING_KEY (or IDENTITY_JWT_SECRET) to sign webhooks")
    digest = hmac.new(key, f"mastery-webhook:{subscription_id}:{version}".encode(), hashlib.sha256).hexdigest()
    return f"whsec_{digest}"


def sign(secret: str, timestamp: int, body: bytes) -> str:
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
    return f"sha256={mac}"


def normalize_events(events: list[str]) -> list[str]:
    cleaned = sorted({event.strip() for event in events if event.strip()})
    if not cleaned:
        raise WebhookError("invalid_input", "Pick at least one event (or \"*\" for all)")
    if "*" in cleaned:
        return ["*"]
    unknown = [event for event in cleaned if event not in OUTBOUND_EVENTS]
    if unknown:
        raise WebhookError("invalid_input", f"Unknown events: {', '.join(unknown)}")
    return cleaned


def _blocked_ip(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved \
        or ip.is_unspecified


def _local_host(host: str) -> bool:
    return host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".localhost")


def check_url(url: str, settings: Settings, *, resolve: bool = False) -> str:
    """The URL if a webhook may be sent there; WebhookError otherwise."""
    parsed = urllib.parse.urlsplit(url.strip())
    host = (parsed.hostname or "").lower()
    if not host or parsed.scheme not in {"https", "http"}:
        raise WebhookError("invalid_input", "Use a full https:// URL")
    if parsed.username or parsed.password:
        raise WebhookError("invalid_input", "Put credentials in the receiver, not in the URL")
    local_ok = not settings.is_production and _local_host(host)
    if parsed.scheme == "http" and not local_ok:
        raise WebhookError("invalid_input", "Webhook URLs must use https")
    if local_ok:
        return url.strip()
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None and _blocked_ip(host):
        raise WebhookError("invalid_input", "Private, loopback and link-local addresses are not allowed")
    if resolve and literal is None:
        try:
            infos = socket.getaddrinfo(host, parsed.port or 443, proto=socket.IPPROTO_TCP)
        except OSError as exc:
            raise WebhookError("unavailable", f"Cannot resolve {host}") from exc
        if any(_blocked_ip(info[4][0]) for info in infos):
            raise WebhookError("invalid_input", f"{host} resolves to a private address")
    return url.strip()


# ------------------------------------------------------------------ storage


@dataclass(frozen=True)
class Subscription:
    subscription_id: UUID
    name: str
    url: str
    events: list[str]
    active: bool
    secret_version: int
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def wants(self, event_name: str) -> bool:
        if event_name == TEST_EVENT:
            return False
        return "*" in self.events or event_name in self.events

    def public(self) -> dict[str, Any]:
        return {"subscription_id": str(self.subscription_id), "name": self.name, "url": self.url,
                "events": self.events, "active": self.active, "secret_version": self.secret_version,
                "created_at": self.created_at, "updated_at": self.updated_at}


class WebhookStore(Protocol):
    async def list(self, *, include_inactive: bool = True) -> list[Subscription]: ...
    async def get(self, subscription_id: UUID) -> Subscription | None: ...
    async def count(self) -> int: ...
    async def create(self, *, name: str, url: str, events: list[str], active: bool, by: UUID | None) -> Subscription: ...
    async def update(self, subscription_id: UUID, **changes: Any) -> Subscription | None: ...
    async def delete(self, subscription_id: UUID) -> bool: ...
    async def delivered(self, subscription_id: UUID, event_key: str) -> bool: ...
    async def record(self, subscription_id: UUID, event_name: str, event_key: str, *, ok: bool,
                     response_status: int | None, error: str | None, duration_ms: int) -> None: ...
    async def deliveries(self, *, subscription_id: UUID | None, status: str | None, limit: int) -> list[dict]: ...


def _sub(row: Any) -> Subscription:
    return Subscription(subscription_id=UUID(str(row["subscription_id"])), name=row["name"], url=row["url"],
                        events=json.loads(row["events_json"] or "[]"), active=bool(row["active"]),
                        secret_version=int(row["secret_version"]), created_at=row.get("created_at"),
                        updated_at=row.get("updated_at"))


_COLUMNS = "subscription_id, name, url, events_json, active, secret_version, created_at, updated_at"


class SQLWebhookStore:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _rows(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        result = await self._session.execute(text(sql), params or {})
        return list(result.mappings().all())

    async def list(self, *, include_inactive: bool = True) -> list[Subscription]:
        where = "deleted_at IS NULL" + ("" if include_inactive else " AND active = 1")
        rows = await self._rows(f"SELECT {_COLUMNS} FROM platform.webhook_subscriptions WHERE {where} "
                                "ORDER BY created_at")
        return [_sub(row) for row in rows]

    async def get(self, subscription_id: UUID) -> Subscription | None:
        rows = await self._rows(f"SELECT {_COLUMNS} FROM platform.webhook_subscriptions "
                                "WHERE subscription_id = :id AND deleted_at IS NULL", {"id": str(subscription_id)})
        return _sub(rows[0]) if rows else None

    async def count(self) -> int:
        rows = await self._rows("SELECT COUNT(*) AS n FROM platform.webhook_subscriptions WHERE deleted_at IS NULL")
        return int(rows[0]["n"])

    async def create(self, *, name: str, url: str, events: list[str], active: bool, by: UUID | None) -> Subscription:
        rows = await self._rows(
            f"""
            INSERT INTO platform.webhook_subscriptions (name, url, events_json, active, created_by)
            OUTPUT {", ".join("inserted." + c.strip() for c in _COLUMNS.split(","))}
            VALUES (:name, :url, :events, :active, :by)
            """,
            {"name": name, "url": url, "events": json.dumps(events), "active": int(active),
             "by": str(by) if by else None},
        )
        await self._session.commit()
        return _sub(rows[0])

    async def update(self, subscription_id: UUID, **changes: Any) -> Subscription | None:
        sets, params = ["updated_at = SYSUTCDATETIME()"], {"id": str(subscription_id)}
        for column in ("name", "url", "active"):
            if changes.get(column) is not None:
                sets.append(f"{column} = :{column}")
                params[column] = int(changes[column]) if column == "active" else changes[column]
        if changes.get("events") is not None:
            sets.append("events_json = :events")
            params["events"] = json.dumps(changes["events"])
        if changes.get("rotate"):
            sets.append("secret_version = secret_version + 1")
        await self._session.execute(
            text(f"UPDATE platform.webhook_subscriptions SET {', '.join(sets)} "
                 "WHERE subscription_id = :id AND deleted_at IS NULL"), params)
        await self._session.commit()
        return await self.get(subscription_id)

    async def delete(self, subscription_id: UUID) -> bool:
        result = await self._session.execute(
            text("UPDATE platform.webhook_subscriptions SET deleted_at = SYSUTCDATETIME(), active = 0 "
                 "WHERE subscription_id = :id AND deleted_at IS NULL"), {"id": str(subscription_id)})
        await self._session.commit()
        return bool(result.rowcount)

    async def delivered(self, subscription_id: UUID, event_key: str) -> bool:
        rows = await self._rows("SELECT 1 AS ok FROM platform.webhook_deliveries WHERE subscription_id = :id "
                                "AND event_key = :key AND status = N'done'",
                                {"id": str(subscription_id), "key": event_key})
        return bool(rows)

    async def record(self, subscription_id: UUID, event_name: str, event_key: str, *, ok: bool,
                     response_status: int | None, error: str | None, duration_ms: int) -> None:
        await self._session.execute(
            text(
                """
                MERGE platform.webhook_deliveries WITH (HOLDLOCK) AS d
                USING (SELECT :id AS subscription_id, :key AS event_key) AS s
                  ON d.subscription_id = s.subscription_id AND d.event_key = s.event_key
                WHEN MATCHED THEN UPDATE SET status = :status, attempts = d.attempts + 1,
                  response_status = :code, error = :error, duration_ms = :ms, updated_at = SYSUTCDATETIME()
                WHEN NOT MATCHED THEN INSERT (subscription_id, event_name, event_key, status, attempts,
                  response_status, error, duration_ms)
                  VALUES (:id, :name, :key, :status, 1, :code, :error, :ms);
                """
            ),
            {"id": str(subscription_id), "key": event_key, "name": event_name, "status": "done" if ok else "failed",
             "code": response_status, "error": (error or None) and error[:1000], "ms": duration_ms},
        )
        await self._session.commit()

    async def deliveries(self, *, subscription_id: UUID | None, status: str | None, limit: int) -> list[dict]:
        clauses, params = [], {"limit": limit}
        if subscription_id:
            clauses.append("subscription_id = :id")
            params["id"] = str(subscription_id)
        if status:
            clauses.append("status = :status")
            params["status"] = status
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = await self._rows(
            f"""SELECT TOP (:limit) delivery_id, subscription_id, event_name, event_key, status, attempts,
                       response_status, error, duration_ms, created_at, updated_at
                FROM platform.webhook_deliveries {where} ORDER BY updated_at DESC""", params)
        return [dict(row) for row in rows]


# ------------------------------------------------------------------ sending


@dataclass(frozen=True)
class SendResult:
    ok: bool
    status: int | None
    error: str | None
    duration_ms: int


class Sender(Protocol):
    async def __call__(self, url: str, body: bytes, headers: dict[str, str], timeout: float) -> SendResult: ...


async def http_send(url: str, body: bytes, headers: dict[str, str], timeout: float) -> SendResult:
    import httpx

    started = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            response = await client.post(url, content=body, headers=headers)
    except httpx.HTTPError as exc:
        return SendResult(False, None, f"{type(exc).__name__}: {exc}"[:500], int((time.monotonic() - started) * 1000))
    elapsed = int((time.monotonic() - started) * 1000)
    ok = 200 <= response.status_code < 300
    return SendResult(ok, response.status_code, None if ok else response.text[:300], elapsed)


def envelope(event: IntegrationEvent) -> bytes:
    return json.dumps({"event": event.name, "key": event.key, "occurred_at": event.occurred_at.isoformat(),
                       "data": event.payload}, ensure_ascii=False, default=str, separators=(",", ":")).encode()


class WebhookService:
    def __init__(self, store: WebhookStore, settings: Settings, sender: Sender = http_send, *,
                 resolve_dns: bool = True) -> None:
        self._store = store
        self._settings = settings
        self._send = sender
        self._resolve = resolve_dns

    # --- subscriptions

    async def list(self) -> list[dict[str, Any]]:
        return [sub.public() for sub in await self._store.list()]

    async def get(self, subscription_id: UUID) -> Subscription:
        sub = await self._store.get(subscription_id)
        if sub is None:
            raise WebhookError("not_found", "Subscription not found")
        return sub

    def _secret(self, sub: Subscription) -> str:
        return signing_secret(self._settings, sub.subscription_id, sub.secret_version)

    async def create(self, *, name: str, url: str, events: list[str], active: bool, by: UUID | None) -> dict:
        if await self._store.count() >= MAX_SUBSCRIPTIONS:
            raise WebhookError("invalid_input", f"At most {MAX_SUBSCRIPTIONS} subscriptions")
        clean_url = check_url(url, self._settings)
        sub = await self._store.create(name=name.strip(), url=clean_url, events=normalize_events(events),
                                       active=active, by=by)
        return {**sub.public(), "signing_secret": self._secret(sub)}

    async def update(self, subscription_id: UUID, *, name: str | None = None, url: str | None = None,
                     events: list[str] | None = None, active: bool | None = None) -> dict:
        await self.get(subscription_id)
        sub = await self._store.update(
            subscription_id, name=name.strip() if name else None,
            url=check_url(url, self._settings) if url else None,
            events=normalize_events(events) if events is not None else None, active=active)
        assert sub is not None
        return sub.public()

    async def rotate(self, subscription_id: UUID) -> dict:
        await self.get(subscription_id)
        sub = await self._store.update(subscription_id, rotate=True)
        assert sub is not None
        return {**sub.public(), "signing_secret": self._secret(sub)}

    async def delete(self, subscription_id: UUID) -> None:
        if not await self._store.delete(subscription_id):
            raise WebhookError("not_found", "Subscription not found")

    async def deliveries(self, *, subscription_id: UUID | None = None, status: str | None = None,
                         limit: int = 50) -> list[dict]:
        return await self._store.deliveries(subscription_id=subscription_id, status=status, limit=limit)

    # --- sending

    async def _post(self, sub: Subscription, event: IntegrationEvent) -> SendResult:
        try:
            await asyncio.to_thread(check_url, sub.url, self._settings, resolve=self._resolve)
        except WebhookError as exc:
            return SendResult(False, None, str(exc), 0)
        body = envelope(event)
        timestamp = int(time.time())
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "MasteryB2B-Webhooks/1",
            "X-Mastery-Event": event.name,
            "X-Mastery-Delivery": event.key,
            "X-Mastery-Timestamp": str(timestamp),
            "X-Mastery-Signature": sign(self._secret(sub), timestamp, body),
        }
        return await self._send(sub.url, body, headers, self._settings.webhooks_timeout_seconds)

    async def test(self, subscription_id: UUID) -> dict:
        """Send a `webhooks.test` event now (not through the outbox) and report what the receiver said."""
        sub = await self.get(subscription_id)
        key = f"test:{subscription_id}:{int(time.time())}"
        event = IntegrationEvent(TEST_EVENT, key, {"subscription": sub.name, "message": "Test delivery"})
        result = await self._post(sub, event)
        await self._store.record(sub.subscription_id, TEST_EVENT, key, ok=result.ok,
                                 response_status=result.status, error=result.error, duration_ms=result.duration_ms)
        return {"ok": result.ok, "response_status": result.status, "error": result.error,
                "duration_ms": result.duration_ms, "event_key": key}

    async def deliver(self, event: IntegrationEvent) -> dict[str, int]:
        """Send ``event`` to every active matching subscription not already served; raise if any failed,
        so the outbox retries (served subscriptions are skipped next time)."""
        stats = {"sent": 0, "skipped": 0, "failed": 0}
        if not self._settings.webhooks_outbound_enabled:
            return stats
        failures: list[str] = []
        for sub in await self._store.list(include_inactive=False):
            if not sub.wants(event.name):
                continue
            if await self._store.delivered(sub.subscription_id, event.key):
                stats["skipped"] += 1
                continue
            result = await self._post(sub, event)
            await self._store.record(sub.subscription_id, event.name, event.key, ok=result.ok,
                                     response_status=result.status, error=result.error,
                                     duration_ms=result.duration_ms)
            if result.ok:
                stats["sent"] += 1
            else:
                stats["failed"] += 1
                failures.append(f"{sub.name}: {result.status or result.error}")
        if failures:
            raise RuntimeError("webhook delivery failed: " + "; ".join(failures)[:1500])
        return stats


async def deliver(event: IntegrationEvent) -> None:
    """Outbox handler for every event in :data:`OUTBOUND_EVENTS`."""
    settings = get_settings()
    if not settings.webhooks_outbound_enabled:
        return
    from app.core.database import get_async_engine

    async with AsyncSession(get_async_engine()) as session:
        await WebhookService(SQLWebhookStore(session), settings).deliver(event)


__all__ = [
    "OUTBOUND_EVENTS",
    "SUBSCRIBER",
    "SQLWebhookStore",
    "Subscription",
    "WebhookError",
    "WebhookService",
    "check_url",
    "deliver",
    "sign",
    "signing_secret",
]
