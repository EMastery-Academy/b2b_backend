"""Inbound webhooks: which receivers exist, one received event with its payload, and replaying it.

The list of received events stays on ``GET /admin/crm/inbound-events`` (dashboard_router). Receiver
secrets live in the environment only: this API says whether each is set, never its value, and cannot
rotate it (change the env value and redeploy).
"""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import Settings, get_settings
from app.modules.identity import AdminUser, get_audit_service, require_permissions
from app.modules.identity.application.services import AuditService
from app.modules.identity.domain.scopes import (
    SALES_READ,
    SALES_WRITE,
    WEBHOOKS_MANAGE,
    WEBHOOKS_READ,
)
from app.modules.sales.infrastructure.dashboard_queries import SalesDashboardQueries
from app.modules.sales.infrastructure.database import get_crm_session
from app.modules.sales.infrastructure.repositories import CrmRepository

router = APIRouter(prefix="/admin/crm", tags=["Admin CRM webhooks"])

_read = require_permissions(WEBHOOKS_READ, WEBHOOKS_MANAGE, SALES_READ, SALES_WRITE)
_manage = require_permissions(WEBHOOKS_MANAGE, SALES_WRITE)

_SECRET_HINTS = ("token", "secret", "password", "key", "auth")


def receivers(settings: Settings) -> list[dict[str, Any]]:
    """Every public endpoint that accepts webhooks, with the source name its events are stored under."""
    try:
        forms = json.loads(settings.crm_form_secrets or "{}")
    except ValueError:
        forms = {}
    return [
        {"source": "bitrix24", "path": "/api/v1/crm/webhooks/bitrix24",
         "purpose": "Bitrix24 outbound webhook: lead/deal add and update", "secret_set":
             bool(settings.bitrix24_outbound_token), "secret_env": "BITRIX24_OUTBOUND_TOKEN", "replayable": True, "logged_as": "inbound events"},
        {"source": "crm", "path": "/api/v1/crm/webhooks/crm",
         "purpose": "Generic CRM webhook (same handling as Bitrix24)", "secret_set":
             bool(settings.bitrix24_outbound_token), "secret_env": "BITRIX24_OUTBOUND_TOKEN", "replayable": True, "logged_as": "inbound events"},
        {"source": "intake", "path": "/api/v1/crm/leads",
         "purpose": "Lead intake from the landing (Pages Functions)", "secret_set": bool(settings.crm_intake_key),
         "secret_env": "CRM_INTAKE_KEY", "replayable": False, "logged_as": "leads (leads.search)"},
        {"source": "forms", "path": "/api/v1/crm/forms/{form_key}",
         "purpose": "Landing-page form submissions (Framer and others)", "secret_set": bool(forms),
         "secret_env": "CRM_FORM_SECRETS", "replayable": False, "logged_as": "form submissions (forms.submissions)"},
        {"source": "activecampaign", "path": "/api/v1/crm/webhooks/activecampaign/{signal}",
         "purpose": "ActiveCampaign automation signals (→ task for the rep)",
         "secret_set": bool(settings.activecampaign_b2b_webhook_token),
         "secret_env": "ACTIVECAMPAIGN_B2B_WEBHOOK_TOKEN", "replayable": False, "logged_as": "inbound events"},
    ]


def redact(value: Any) -> Any:
    """Payload as stored, with anything that looks like a credential masked."""
    if isinstance(value, dict):
        return {key: "***" if any(hint in str(key).lower() for hint in _SECRET_HINTS) else redact(item)
                for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


@router.get("/inbound-sources", summary="Webhook receivers, whether their secret is set, last 24 hours")
async def list_inbound_sources(
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> list[dict[str, Any]]:
    health = await SalesDashboardQueries(session).inbound_health()
    out = []
    for receiver in receivers(settings):
        mine = [row for row in health if row["source"] == receiver["source"]]
        out.append({
            **receiver,
            "last_24h": {row["status"]: int(row["n"]) for row in mine},
            "last_received_at": max((row["last_received_at"] for row in mine), default=None),
        })
    return out


@router.get("/inbound-events/{event_id}", summary="One received webhook with its (redacted) payload")
async def get_inbound_event(
    event_id: UUID,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
) -> dict[str, Any]:
    row = await SalesDashboardQueries(session).get_inbound_event(str(event_id))
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Event not found")
    raw = row.pop("payload_json", None)
    try:
        payload = json.loads(raw) if raw else {}
    except ValueError:
        payload = {"_raw": str(raw)[:2000]}
    return {**row, "payload": redact(payload), "replayable": row["source"] != "activecampaign"}


@router.post("/inbound-events/{event_id}/replay", summary="Process a CRM webhook again")
async def replay_inbound_event(
    event_id: UUID,
    admin: AdminUser = Depends(_manage),
    session: AsyncSession = Depends(get_crm_session),
    audit: AuditService = Depends(get_audit_service),
) -> dict[str, Any]:
    if not await CrmRepository(session).replay_event(str(event_id)):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="No replayable event with this id (ActiveCampaign signals are never replayed)")
    await audit.record(actor=admin, action="crm.inbound_event.replay", entity_type="inbound_event",
                       entity_id=str(event_id))
    return {"status": "queued", "event_id": str(event_id),
            "note": "The reconcile loop routes it again within a couple of minutes."}
