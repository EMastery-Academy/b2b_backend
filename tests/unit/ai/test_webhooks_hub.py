"""Webhooks hub: outbound signing and URL rules, idempotent delivery through the outbox, the tools'
confirm step and that no tool ever returns a receiver secret. No network, no database."""

from __future__ import annotations

import hashlib
import hmac
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest

import app.ai.toolkit  # noqa: F401 - registers every tool
import app.ai.toolkit.webhooks as webhook_tools
from app.ai.toolkit.base import TOOLKIT, AiAdmin, ToolContext
from app.core.config import get_settings
from app.core.mcp.toolkit import Risk, run_tool
from app.platform import webhooks
from app.platform.events import IntegrationEvent, subscribers_for
from app.platform.webhooks import (
    OUTBOUND_EVENTS,
    SendResult,
    Subscription,
    WebhookError,
    WebhookService,
    check_url,
    sign,
    signing_secret,
)

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _settings(**update):
    base = {"environment": "production", "webhooks_signing_key": "k" * 40, "webhooks_outbound_enabled": True}
    return get_settings().model_copy(update={**base, **update})


class FakeStore:
    def __init__(self) -> None:
        self.subs: dict[UUID, Subscription] = {}
        self.rows: dict[tuple[UUID, str], dict] = {}

    async def list(self, *, include_inactive: bool = True):
        return [s for s in self.subs.values() if include_inactive or s.active]

    async def get(self, subscription_id):
        return self.subs.get(subscription_id)

    async def count(self):
        return len(self.subs)

    async def create(self, *, name, url, events, active, by):
        sub = Subscription(uuid4(), name, url, events, active, 1)
        self.subs[sub.subscription_id] = sub
        return sub

    async def update(self, subscription_id, **changes):
        sub = self.subs[subscription_id]
        fields = {k: v for k, v in changes.items() if k in {"name", "url", "events", "active"} and v is not None}
        version = sub.secret_version + 1 if changes.get("rotate") else sub.secret_version
        sub = Subscription(sub.subscription_id, fields.get("name", sub.name), fields.get("url", sub.url),
                           fields.get("events", sub.events), fields.get("active", sub.active), version)
        self.subs[subscription_id] = sub
        return sub

    async def delete(self, subscription_id):
        return self.subs.pop(subscription_id, None) is not None

    async def delivered(self, subscription_id, event_key):
        return self.rows.get((subscription_id, event_key), {}).get("status") == "done"

    async def record(self, subscription_id, event_name, event_key, *, ok, response_status, error, duration_ms):
        row = self.rows.setdefault((subscription_id, event_key), {"attempts": 0})
        row.update(status="done" if ok else "failed", attempts=row["attempts"] + 1, code=response_status)

    async def deliveries(self, *, subscription_id, status, limit):
        return [{"key": key, **row} for key, row in self.rows.items()][:limit]


class Sender:
    def __init__(self, fail_urls: set[str] = frozenset()) -> None:
        self.calls: list[tuple[str, bytes, dict]] = []
        self.fail = set(fail_urls)

    async def __call__(self, url, body, headers, timeout):
        self.calls.append((url, body, headers))
        ok = url not in self.fail
        return SendResult(ok, 200 if ok else 500, None if ok else "boom", 3)


def _service(store=None, sender=None, **settings):
    return WebhookService(store or FakeStore(), _settings(**settings), sender or Sender(), resolve_dns=False)


# ------------------------------------------------------------------ rules


def test_every_outbound_event_is_an_outbox_subscription_of_the_sender() -> None:
    for name in OUTBOUND_EVENTS:
        assert webhooks.SUBSCRIBER in subscribers_for(name)


def test_the_secret_is_derived_and_changes_with_the_version() -> None:
    settings = _settings()
    sub_id = uuid4()
    first = signing_secret(settings, sub_id, 1)
    assert first.startswith("whsec_") and first == signing_secret(settings, sub_id, 1)
    assert first != signing_secret(settings, sub_id, 2)
    assert first != signing_secret(settings, uuid4(), 1)


def test_the_signature_covers_timestamp_and_body() -> None:
    body = b'{"a":1}'
    expected = hmac.new(b"whsec_x", b"1700000000." + body, hashlib.sha256).hexdigest()
    assert sign("whsec_x", 1700000000, body) == f"sha256={expected}"


@pytest.mark.parametrize("url", ["http://partner.example.com/hook", "https://10.0.0.5/x", "https://127.0.0.1/x",
                                 "https://169.254.169.254/latest", "ftp://x.example.com", "https://u:p@x.example.com",
                                 "http://localhost:9000/hook"])
def test_unsafe_urls_are_refused_in_production(url: str) -> None:
    with pytest.raises(WebhookError):
        check_url(url, _settings())


def test_localhost_http_is_allowed_outside_production() -> None:
    assert check_url("http://localhost:9000/hook", _settings(environment="development"))
    assert check_url("https://hooks.partner.example.com/b2b", _settings())


def test_unknown_events_are_refused_and_star_wins() -> None:
    with pytest.raises(WebhookError):
        webhooks.normalize_events(["sales.nope"])
    assert webhooks.normalize_events(["sales.milestone", "*"]) == ["*"]


# ------------------------------------------------------------------ delivery


async def test_create_returns_the_secret_once_and_list_never_does() -> None:
    service = _service()
    out = await service.create(name="Partner", url="https://hooks.partner.example.com/b2b",
                               events=["sales.milestone"], active=True, by=None)
    assert out["signing_secret"].startswith("whsec_")
    assert all("signing_secret" not in sub for sub in await service.list())


async def test_deliver_signs_sends_and_skips_what_was_already_delivered() -> None:
    store, sender = FakeStore(), Sender(fail_urls={"https://b.example.com/h"})
    service = _service(store, sender)
    a = await service.create(name="A", url="https://a.example.com/h", events=["*"], active=True, by=None)
    await service.create(name="B", url="https://b.example.com/h", events=["sales.milestone"], active=True, by=None)
    await service.create(name="C", url="https://c.example.com/h", events=["marketing.unsubscribed"], active=True,
                         by=None)
    event = IntegrationEvent("sales.milestone", "lead:1:won", {"lead_id": "1"},
                             datetime(2026, 12, 14, tzinfo=UTC))

    with pytest.raises(RuntimeError, match="B"):
        await service.deliver(event)  # B failed → the outbox retries the event
    assert [call[0] for call in sender.calls] == ["https://a.example.com/h", "https://b.example.com/h"]

    url, body, headers = sender.calls[0]
    secret = signing_secret(_settings(), a["subscription_id"], 1)
    assert headers["X-Mastery-Signature"] == sign(secret, int(headers["X-Mastery-Timestamp"]), body)
    assert headers["X-Mastery-Delivery"] == "lead:1:won"
    assert json.loads(body)["event"] == "sales.milestone"

    sender.fail.clear()
    stats = await service.deliver(event)  # the retry: A is not sent twice
    assert stats == {"sent": 1, "skipped": 1, "failed": 0}
    assert [call[0] for call in sender.calls[2:]] == ["https://b.example.com/h"]


async def test_paused_subscriptions_and_the_kill_switch_send_nothing() -> None:
    store, sender = FakeStore(), Sender()
    service = _service(store, sender)
    sub = await service.create(name="A", url="https://a.example.com/h", events=["*"], active=True, by=None)
    await service.update(UUID(sub["subscription_id"]), active=False)
    event = IntegrationEvent("sales.milestone", "k1", {})
    assert (await service.deliver(event))["sent"] == 0
    await service.update(UUID(sub["subscription_id"]), active=True)
    off = WebhookService(store, _settings(webhooks_outbound_enabled=False), sender, resolve_dns=False)
    assert (await off.deliver(event))["sent"] == 0
    assert sender.calls == []


async def test_rotate_changes_the_secret() -> None:
    service = _service()
    sub = await service.create(name="A", url="https://a.example.com/h", events=["*"], active=True, by=None)
    rotated = await service.rotate(UUID(sub["subscription_id"]))
    assert rotated["secret_version"] == 2 and rotated["signing_secret"] != sub["signing_secret"]


# ------------------------------------------------------------------ tools


def _ctx(capabilities=frozenset({"destructive"})) -> ToolContext:
    admin = AiAdmin(UUID(int=1), "admin@example.com", "Admin", "active", frozenset({"*"}))
    return ToolContext(admin=admin, session=None, secret="test-secret", token_scopes=frozenset({"*"}),
                       capabilities=capabilities)


async def _call(ctx: ToolContext, name: str, args: dict):
    outcome = await run_tool(TOOLKIT, ctx, name, args)
    return outcome.data if outcome.ok else {"error": outcome.error}


@pytest.fixture
def tool_world(monkeypatch):
    store, sender = FakeStore(), Sender()
    monkeypatch.setattr(webhook_tools, "_service",
                        lambda ctx: WebhookService(store, _settings(), sender, resolve_dns=False))
    monkeypatch.setattr(webhook_tools.ToolContext, "record", lambda self, *a, **k: None, raising=False)
    return store, sender


def test_webhook_tools_are_registered_with_their_risks() -> None:
    ours = {name: item for name, item in TOOLKIT.items() if name.startswith("webhooks.")}
    assert len(ours) == 14
    assert ours["webhooks.rotate_secret"].risk is Risk.DESTRUCTIVE
    assert ours["webhooks.delete"].risk is Risk.DESTRUCTIVE
    assert ours["webhooks.inbound_replay"].risk is Risk.WRITE
    assert all(item.scopes for item in ours.values())


async def test_rotate_needs_a_dry_run_then_a_confirm(tool_world) -> None:
    store, _ = tool_world
    ctx = _ctx()
    created = await _call(ctx, "webhooks.create", {
        "name": "Partner", "url": "https://hooks.partner.example.com/b2b", "events": ["*"]})
    sub_id = created["subscription_id"]

    refused = await _call(ctx, "webhooks.rotate_secret", {"subscription_id": sub_id, "dry_run": False})
    assert refused["error"]["code"] == "confirm_required"

    dry = await _call(ctx, "webhooks.rotate_secret", {"subscription_id": sub_id})
    assert dry["dry_run"] is True and "signing_secret" not in json.dumps(dry)
    done = await _call(ctx, "webhooks.rotate_secret", {
        "subscription_id": sub_id, "dry_run": False, "confirm_token": dry["confirm_token"]})
    assert done["secret_version"] == 2 and done["signing_secret"] != created["signing_secret"]

    # the token was bound to version 1: it cannot rotate again
    again = await _call(ctx, "webhooks.rotate_secret", {
        "subscription_id": sub_id, "dry_run": False, "confirm_token": dry["confirm_token"]})
    assert again["error"]["code"] == "invalid_input" and "changed" in again["error"]["message"]


async def test_list_tool_never_returns_a_secret(tool_world) -> None:
    ctx = _ctx()
    await _call(ctx, "webhooks.create", {"name": "P", "url": "https://p.example.com/h"})
    listed = await _call(ctx, "webhooks.list", {})
    assert "whsec_" not in json.dumps(listed, default=str)


async def test_inbound_sources_never_return_a_secret_value(monkeypatch) -> None:
    from app.modules.sales.infrastructure import dashboard_queries
    from app.modules.sales.presentation import inbound_router

    secret = "super-secret-token-value"

    async def health(self):
        return [{"source": "bitrix24", "status": "signalled", "n": 3, "last_received_at": None}]

    monkeypatch.setattr(dashboard_queries.SalesDashboardQueries, "inbound_health", health)

    @asynccontextmanager
    async def session():
        yield None

    monkeypatch.setattr(webhook_tools, "_crm_session", session)
    monkeypatch.setattr(webhook_tools, "get_settings", lambda: get_settings().model_copy(update={
        "bitrix24_outbound_token": secret, "activecampaign_b2b_webhook_token": secret}))
    out = await _call(_ctx(), "webhooks.inbound_sources", {})
    assert secret not in json.dumps(out, default=str)
    bitrix = next(row for row in out if row["source"] == "bitrix24")
    assert bitrix["secret_set"] is True and bitrix["last_24h"] == {"signalled": 3}
    assert inbound_router.redact({"token": "x", "data": {"FIELDS": {"ID": 1}, "auth": {"a": 1}}}) == {
        "token": "***", "data": {"FIELDS": {"ID": 1}, "auth": "***"}}
