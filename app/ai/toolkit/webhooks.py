"""Webhooks hub: inbound receivers and events (view, replay), the outbox (view, retry) and outbound
subscriptions (create, change, rotate the signing secret, test, delete, delivery log).

Same services as the REST routes (`/admin/crm/inbound-*`, `/admin/platform/outbox`,
`/admin/platform/webhooks`). Receiver secrets live in the environment: tools say whether each is set,
never its value, and cannot rotate it. An outbound signing secret is shown only by create and rotate.
"""

from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from pydantic import Field

from app.ai.toolkit._routes import call
from app.ai.toolkit.base import Input, Risk, ToolContext, ToolError, tool
from app.core.config import get_settings
from app.modules.identity.domain.scopes import (
    INTEGRATIONS_ADMIN,
    INTEGRATIONS_READ,
    SALES_READ,
    SALES_WRITE,
    WEBHOOKS_MANAGE,
    WEBHOOKS_READ,
)

READ = (WEBHOOKS_READ, WEBHOOKS_MANAGE)
MANAGE = (WEBHOOKS_MANAGE,)
INBOUND_READ = (WEBHOOKS_READ, WEBHOOKS_MANAGE, SALES_READ, SALES_WRITE)
INBOUND_MANAGE = (WEBHOOKS_MANAGE, SALES_WRITE)
OUTBOX_READ = (WEBHOOKS_READ, WEBHOOKS_MANAGE, INTEGRATIONS_READ, INTEGRATIONS_ADMIN)
OUTBOX_MANAGE = (WEBHOOKS_MANAGE, INTEGRATIONS_ADMIN)


def _crm_session():  # type: ignore[no-untyped-def]
    from app.modules.sales.infrastructure.database import crm_session

    return crm_session()


def _service(ctx: ToolContext):  # type: ignore[no-untyped-def]
    from app.platform.webhooks import SQLWebhookStore, WebhookService

    return WebhookService(SQLWebhookStore(ctx.session), get_settings())


async def _run(awaitable):  # type: ignore[no-untyped-def]
    from app.platform.webhooks import WebhookError

    try:
        return await awaitable
    except WebhookError as exc:
        raise ToolError(exc.code, str(exc)) from exc


class NoInput(Input):
    pass


# ------------------------------------------------------------------ inbound


@tool("webhooks.inbound_sources", title="Webhook receivers", scopes=INBOUND_READ)
async def inbound_sources(ctx: ToolContext, data: NoInput) -> list[dict[str, Any]]:
    """Every endpoint that receives webhooks (Bitrix24, CRM, intake, forms, ActiveCampaign): its path, whether
    its secret is set (never the value), whether its events can be replayed, and counts per status for the
    last 24 hours."""
    from app.modules.sales.presentation import inbound_router

    async with _crm_session() as session:
        return await call(inbound_router.list_inbound_sources(_=ctx.user, session=session, settings=get_settings()))


class InboundEventsIn(Input):
    source: str | None = Field(default=None, max_length=40, description="bitrix24, crm, activecampaign …")
    status: Literal["received", "signalled", "ignored", "failed"] | None = None
    limit: int = Field(default=30, ge=1, le=200)
    offset: int = Field(default=0, ge=0)


@tool("webhooks.inbound_events", title="Received webhooks", scopes=INBOUND_READ)
async def inbound_events(ctx: ToolContext, data: InboundEventsIn) -> dict[str, Any]:
    """Webhooks received from the CRM and ActiveCampaign, newest first, with status, attempts and the last
    error, plus a per-source health summary of the last 24 hours."""
    from app.modules.sales.presentation import dashboard_router

    async with _crm_session() as session:
        page = await call(dashboard_router.list_inbound_events(limit=data.limit, offset=data.offset,
                                                               source=data.source, event_status=data.status,
                                                               _=ctx.user, session=session))
    return page.model_dump(mode="json")


class EventIn(Input):
    event_id: UUID


@tool("webhooks.inbound_event", title="One received webhook", scopes=INBOUND_READ)
async def inbound_event(ctx: ToolContext, data: EventIn) -> dict[str, Any]:
    """One received webhook with its payload (credential-like fields masked) and whether it can be replayed."""
    from app.modules.sales.presentation import inbound_router

    async with _crm_session() as session:
        return await call(inbound_router.get_inbound_event(event_id=data.event_id, _=ctx.user, session=session))


@tool("webhooks.inbound_replay", title="Replay a CRM webhook", scopes=INBOUND_MANAGE, risk=Risk.WRITE)
async def inbound_replay(ctx: ToolContext, data: EventIn) -> dict[str, Any]:
    """Process a Bitrix24/CRM webhook again (e.g. after fixing a stage mapping): the reconcile loop routes it
    within a couple of minutes. Routing is idempotent per lead/deal journey. ActiveCampaign signals are never
    replayed (they would create a second task for the rep)."""
    from app.modules.sales.infrastructure.repositories import CrmRepository

    async with _crm_session() as session:
        if not await CrmRepository(session).replay_event(str(data.event_id)):
            raise ToolError("not_found", "No replayable event with this id (ActiveCampaign signals are never replayed)")
    ctx.record("crm.inbound_event.replay", "inbound_event", data.event_id, None, None)
    return {"status": "queued", "event_id": str(data.event_id)}


# ------------------------------------------------------------------ outbox


class OutboxIn(Input):
    status: Literal["pending", "done", "dead"] | None = None
    event_name: str | None = Field(default=None, max_length=120)
    limit: int = Field(default=50, ge=1, le=500)


@tool("webhooks.outbox", title="Event deliveries (outbox)", scopes=OUTBOX_READ)
async def outbox(ctx: ToolContext, data: OutboxIn) -> list[dict[str, Any]]:
    """Integration events queued between modules and to outbound webhooks: event, subscriber, status
    (pending/done/dead), attempts and last error. `dead` rows gave up after every retry."""
    from app.platform import router as platform_router

    return await call(platform_router.list_outbox(status_filter=data.status, event_name=data.event_name,
                                                  limit=data.limit, _a=ctx.user, session=ctx.session))


class OutboxRetryIn(Input):
    outbox_id: int = Field(gt=0)


@tool("webhooks.outbox_retry", title="Retry an event delivery", scopes=OUTBOX_MANAGE, risk=Risk.WRITE)
async def outbox_retry(ctx: ToolContext, data: OutboxRetryIn) -> dict[str, Any]:
    """Deliver a dead (or waiting) outbox row again now, with a fresh attempt budget. Subscribers are
    idempotent per event key."""
    from app.platform.outbox import requeue

    if not await requeue(ctx.session, data.outbox_id):
        raise ToolError("not_found", "No retryable delivery with this id")
    ctx.record("platform.outbox.retry", "outbox", data.outbox_id, None, None)
    return {"status": "queued", "outbox_id": data.outbox_id}


# ------------------------------------------------------------------ outbound subscriptions


@tool("webhooks.events", title="Events partners can subscribe to", scopes=READ)
async def events(ctx: ToolContext, data: NoInput) -> dict[str, Any]:
    """The outbound event names with what each means, whether sending is switched on, and how deliveries are
    signed (for the receiving developer)."""
    from app.platform.webhooks import OUTBOUND_EVENTS

    return {"enabled": get_settings().webhooks_outbound_enabled,
            "events": [{"name": name, "description": text} for name, text in OUTBOUND_EVENTS.items()],
            "headers": ["X-Mastery-Event", "X-Mastery-Delivery (event key, for idempotency)",
                        "X-Mastery-Timestamp", "X-Mastery-Signature"],
            "signature": "sha256=HMAC_SHA256(signing_secret, f\"{X-Mastery-Timestamp}.{raw body}\")"}


@tool("webhooks.list", title="Outbound webhook subscriptions", scopes=READ)
async def list_subscriptions(ctx: ToolContext, data: NoInput) -> list[dict[str, Any]]:
    """Subscribed URLs with their events and whether each is active (never the signing secret)."""
    return await _run(_service(ctx).list())


class CreateIn(Input):
    name: str = Field(min_length=1, max_length=120)
    url: str = Field(min_length=8, max_length=500, description="https URL of the receiver")
    events: list[str] = Field(default_factory=lambda: ["*"], max_length=40,
                              description='Event names from webhooks.events, or ["*"] for all')
    active: bool = True


@tool("webhooks.create", title="Subscribe a URL to events", scopes=MANAGE, risk=Risk.WRITE)
async def create(ctx: ToolContext, data: CreateIn) -> dict[str, Any]:
    """Start sending signed event POSTs to a partner URL. The reply carries the signing secret ONCE: hand it to
    the receiving developer and do not repeat it elsewhere."""
    out = await _run(_service(ctx).create(name=data.name, url=data.url, events=data.events, active=data.active,
                                          by=ctx.user.admin_user_id))
    ctx.record("platform.webhook.create", "webhook_subscription", out["subscription_id"], None,
               {"url": out["url"], "events": out["events"]})
    return out


class UpdateIn(Input):
    subscription_id: UUID
    name: str | None = Field(default=None, min_length=1, max_length=120)
    url: str | None = Field(default=None, min_length=8, max_length=500)
    events: list[str] | None = Field(default=None, max_length=40)
    active: bool | None = Field(default=None, description="false pauses sending")


@tool("webhooks.update", title="Change or pause a subscription", scopes=MANAGE, risk=Risk.WRITE)
async def update(ctx: ToolContext, data: UpdateIn) -> dict[str, Any]:
    """Rename, point at a new URL, change the events, or pause/resume (active)."""
    changes = data.model_dump(exclude={"subscription_id"})
    out = await _run(_service(ctx).update(data.subscription_id, **changes))
    ctx.record("platform.webhook.update", "webhook_subscription", data.subscription_id, None,
               {k: v for k, v in changes.items() if v is not None})
    return out


class GuardedIn(Input):
    subscription_id: UUID
    dry_run: bool = True
    confirm_token: str | None = None


@tool("webhooks.rotate_secret", title="Rotate a signing secret", scopes=MANAGE, risk=Risk.DESTRUCTIVE)
async def rotate_secret(ctx: ToolContext, data: GuardedIn) -> dict[str, Any]:
    """Issue a new signing secret. The old one stops verifying at once, so the receiver rejects deliveries until
    it is updated. Two steps: dry run, then confirm. The new secret is shown once."""
    service = _service(ctx)
    sub = await _run(service.get(data.subscription_id))
    target = f"webhook:{sub.subscription_id}:rotate:{sub.secret_version}"
    if data.dry_run:
        return {"dry_run": True, "subscription": sub.public(), "confirm_token": ctx.confirm_token(target)}
    ctx.check_confirm(data.confirm_token, target)
    out = await _run(service.rotate(data.subscription_id))
    ctx.record("platform.webhook.rotate", "webhook_subscription", data.subscription_id, None,
               {"secret_version": out["secret_version"]})
    return out


@tool("webhooks.delete", title="Delete a subscription", scopes=MANAGE, risk=Risk.DESTRUCTIVE)
async def delete(ctx: ToolContext, data: GuardedIn) -> dict[str, Any]:
    """Stop sending to this URL for good (use webhooks.update active=false to pause instead). Two steps."""
    service = _service(ctx)
    sub = await _run(service.get(data.subscription_id))
    target = f"webhook:{sub.subscription_id}:delete"
    if data.dry_run:
        return {"dry_run": True, "subscription": sub.public(), "confirm_token": ctx.confirm_token(target)}
    ctx.check_confirm(data.confirm_token, target)
    await _run(service.delete(data.subscription_id))
    ctx.record("platform.webhook.delete", "webhook_subscription", data.subscription_id, sub.public(), None)
    return {"status": "deleted", "subscription_id": str(data.subscription_id)}


class TestIn(Input):
    subscription_id: UUID


@tool("webhooks.test", title="Send a test event", scopes=MANAGE, risk=Risk.WRITE)
async def test(ctx: ToolContext, data: TestIn) -> dict[str, Any]:
    """POST a signed `webhooks.test` event to the subscription now and report the receiver's HTTP status."""
    out = await _run(_service(ctx).test(data.subscription_id))
    ctx.record("platform.webhook.test", "webhook_subscription", data.subscription_id, None,
               {"ok": out["ok"], "status": out["response_status"]})
    return out


class DeliveriesIn(Input):
    subscription_id: UUID | None = None
    status: Literal["done", "failed"] | None = None
    limit: int = Field(default=50, ge=1, le=500)


@tool("webhooks.deliveries", title="Outbound delivery log", scopes=READ)
async def deliveries(ctx: ToolContext, data: DeliveriesIn) -> list[dict[str, Any]]:
    """Recent outbound deliveries: event, status, attempts, receiver HTTP status, error and duration. A failed
    delivery is retried by the outbox (see webhooks.outbox for its next attempt)."""
    return await _run(_service(ctx).deliveries(subscription_id=data.subscription_id, status=data.status,
                                               limit=data.limit))
