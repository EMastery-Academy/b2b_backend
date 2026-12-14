"""Outbound webhooks admin API: subscriptions, signing-secret rotation, test sends, delivery log.

Reading needs ``webhooks:read``; every change needs ``webhooks:manage``. The signing secret is returned
only by create and rotate.
"""

from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import Settings, get_settings
from app.core.database import get_async_session
from app.modules.identity import AdminUser, get_audit_service, require_permissions
from app.modules.identity.application.services import AuditService
from app.modules.identity.domain.scopes import WEBHOOKS_MANAGE, WEBHOOKS_READ
from app.platform.webhooks import (
    OUTBOUND_EVENTS,
    SQLWebhookStore,
    WebhookError,
    WebhookService,
)

router = APIRouter(prefix="/admin/platform/webhooks", tags=["Admin: webhooks"])

_read = require_permissions(WEBHOOKS_READ, WEBHOOKS_MANAGE)
_manage = require_permissions(WEBHOOKS_MANAGE)

_HTTP = {"invalid_input": status.HTTP_422_UNPROCESSABLE_ENTITY, "not_found": status.HTTP_404_NOT_FOUND,
         "unavailable": status.HTTP_503_SERVICE_UNAVAILABLE}


def http_error(exc: WebhookError) -> HTTPException:
    return HTTPException(status_code=_HTTP.get(exc.code, 400), detail=str(exc))


def get_webhook_service(session: AsyncSession = Depends(get_async_session),
                        settings: Settings = Depends(get_settings)) -> WebhookService:
    return WebhookService(SQLWebhookStore(session), settings)


class SubscriptionIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    url: str = Field(min_length=8, max_length=500)
    events: list[str] = Field(default_factory=lambda: ["*"], max_length=40)
    active: bool = True


class SubscriptionPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    url: str | None = Field(default=None, min_length=8, max_length=500)
    events: list[str] | None = Field(default=None, max_length=40)
    active: bool | None = None


@router.get("/events", summary="Events a subscription can receive")
async def list_events(_: AdminUser = Depends(_read), settings: Settings = Depends(get_settings)) -> dict[str, Any]:
    return {"enabled": settings.webhooks_outbound_enabled,
            "events": [{"name": name, "description": text} for name, text in OUTBOUND_EVENTS.items()],
            "signature": "X-Mastery-Signature: sha256=HMAC_SHA256(secret, f\"{X-Mastery-Timestamp}.{raw body}\")"}


@router.get("", summary="Outbound webhook subscriptions")
async def list_subscriptions(_: AdminUser = Depends(_read),
                             service: WebhookService = Depends(get_webhook_service)) -> list[dict[str, Any]]:
    return await service.list()


@router.post("", status_code=status.HTTP_201_CREATED, summary="Subscribe a URL (returns the signing secret once)")
async def create_subscription(body: SubscriptionIn, admin: AdminUser = Depends(_manage),
                              service: WebhookService = Depends(get_webhook_service),
                              audit: AuditService = Depends(get_audit_service)) -> dict[str, Any]:
    try:
        out = await service.create(name=body.name, url=body.url, events=body.events, active=body.active,
                                   by=admin.admin_user_id)
    except WebhookError as exc:
        raise http_error(exc) from exc
    await audit.record(actor=admin, action="platform.webhook.create", entity_type="webhook_subscription",
                       entity_id=out["subscription_id"], after={"url": out["url"], "events": out["events"]})
    return out


@router.patch("/{subscription_id}", summary="Change a subscription")
async def update_subscription(subscription_id: UUID, body: SubscriptionPatch, admin: AdminUser = Depends(_manage),
                              service: WebhookService = Depends(get_webhook_service),
                              audit: AuditService = Depends(get_audit_service)) -> dict[str, Any]:
    try:
        out = await service.update(subscription_id, **body.model_dump())
    except WebhookError as exc:
        raise http_error(exc) from exc
    await audit.record(actor=admin, action="platform.webhook.update", entity_type="webhook_subscription",
                       entity_id=str(subscription_id), after=body.model_dump(exclude_none=True))
    return out


@router.post("/{subscription_id}/rotate", summary="New signing secret (the old one stops working at once)")
async def rotate_secret(subscription_id: UUID, admin: AdminUser = Depends(_manage),
                        service: WebhookService = Depends(get_webhook_service),
                        audit: AuditService = Depends(get_audit_service)) -> dict[str, Any]:
    try:
        out = await service.rotate(subscription_id)
    except WebhookError as exc:
        raise http_error(exc) from exc
    await audit.record(actor=admin, action="platform.webhook.rotate", entity_type="webhook_subscription",
                       entity_id=str(subscription_id), after={"secret_version": out["secret_version"]})
    return out


@router.post("/{subscription_id}/test", summary="Send a test event now")
async def test_subscription(subscription_id: UUID, admin: AdminUser = Depends(_manage),
                            service: WebhookService = Depends(get_webhook_service),
                            audit: AuditService = Depends(get_audit_service)) -> dict[str, Any]:
    try:
        out = await service.test(subscription_id)
    except WebhookError as exc:
        raise http_error(exc) from exc
    await audit.record(actor=admin, action="platform.webhook.test", entity_type="webhook_subscription",
                       entity_id=str(subscription_id), after={"ok": out["ok"], "status": out["response_status"]})
    return out


@router.delete("/{subscription_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Delete a subscription")
async def delete_subscription(subscription_id: UUID, admin: AdminUser = Depends(_manage),
                              service: WebhookService = Depends(get_webhook_service),
                              audit: AuditService = Depends(get_audit_service)) -> None:
    try:
        await service.delete(subscription_id)
    except WebhookError as exc:
        raise http_error(exc) from exc
    await audit.record(actor=admin, action="platform.webhook.delete", entity_type="webhook_subscription",
                       entity_id=str(subscription_id))


@router.get("/deliveries", summary="Delivery log, newest first")
async def list_deliveries(subscription_id: UUID | None = Query(default=None),
                          delivery_status: Literal["done", "failed"] | None = Query(default=None, alias="status"),
                          limit: int = Query(default=50, ge=1, le=500), _: AdminUser = Depends(_read),
                          service: WebhookService = Depends(get_webhook_service)) -> list[dict[str, Any]]:
    return await service.deliveries(subscription_id=subscription_id, status=delivery_status, limit=limit)
