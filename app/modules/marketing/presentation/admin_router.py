"""Admin view of marketing: ActiveCampaign readiness and setup, the backend automations (rows,
switches, copy), their runs and one contact as the automations see it. Gated by the marketing scopes.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import Settings, get_settings
from app.modules.identity import AdminUser, require_permissions
from app.modules.identity.domain.scopes import MARKETING_READ, MARKETING_WRITE
from app.modules.marketing.application.automations import automations_on
from app.modules.marketing.domain.automations import AUTOMATIONS, Action, enabled, template_keys
from app.modules.marketing.domain.events import CONTACT_FIELDS, SALES_SIGNAL_KEYS, MarketingEvent, event_tag
from app.modules.marketing.domain.intent import WINDOW, email_key
from app.modules.marketing.infrastructure.database import get_marketing_session
from app.modules.marketing.infrastructure.repositories import MarketingRepository
from app.modules.marketing.infrastructure.temporal import get_marketing_starter
from app.modules.marketing.presentation.schemas import MarketingTemplateIn

logger = logging.getLogger("app.marketing.admin")

router = APIRouter(prefix="/admin/crm", tags=["Admin marketing"])

_read = require_permissions(MARKETING_READ, MARKETING_WRITE)
_write = require_permissions(MARKETING_WRITE)


# --------------------------------------------------------------------------- ActiveCampaign


def _activecampaign(settings: Settings):
    from app.modules.integrations.infrastructure.activecampaign.client import (
        ActiveCampaignNotConfigured,
        get_activecampaign_client,
    )

    try:
        return get_activecampaign_client(settings)
    except ActiveCampaignNotConfigured as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


@router.get("/activecampaign/status")
async def activecampaign_status(
    _: AdminUser = Depends(_read),
    settings: Settings = Depends(get_settings),
) -> dict:
    """ActiveCampaign readiness for the B2B automations (read-only): fields, event tracking, switches."""
    from app.modules.integrations.infrastructure.activecampaign.client import ActiveCampaignError

    client = _activecampaign(settings)
    try:
        fields = await client.field_ids(refresh=True)
        tracking = await client.request("GET", "/eventTracking")
    except ActiveCampaignError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    return {
        "enabled": settings.activecampaign_b2b_enabled,
        "marketing_emails": settings.crm_marketing_emails,
        "list_id": settings.activecampaign_b2b_list_id,
        "assessment_list_id": settings.activecampaign_b2b_assessment_list_id,
        "event_tracking_enabled": bool(((tracking or {}).get("eventTracking") or {}).get("enabled")),
        "events_configured": bool(settings.activecampaign_b2b_account_id and settings.activecampaign_b2b_event_key),
        "webhook_configured": bool(settings.activecampaign_b2b_webhook_token),
        "missing_fields": [f.perstag for f in CONTACT_FIELDS if f.perstag not in fields],
        "events": {e.value: event_tag(e) for e in MarketingEvent},
        "signals": sorted(SALES_SIGNAL_KEYS),
    }


@router.post("/activecampaign/setup")
async def activecampaign_setup(
    _: AdminUser = Depends(_write),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Idempotent: create the B2B contact fields, switch Event Tracking on, register the events."""
    from app.modules.integrations.infrastructure.activecampaign.client import ActiveCampaignError

    client = _activecampaign(settings)
    try:
        report = await client.ensure_marketing_setup(
            fields=[(f.perstag, f.title, f.type) for f in CONTACT_FIELDS],
            events=[e.value for e in MarketingEvent],
            enable_event_tracking=True,
        )
    except ActiveCampaignError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    logger.info("crm_activecampaign_setup", extra={k: str(v)[:200] for k, v in report.items()})
    return report


# --------------------------------------------------------------------------- marketing automations



@router.get("/marketing/automations")
async def marketing_automations(
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_marketing_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """The backend marketing automations (replacing the AC builder): rows, switches, copy readiness."""
    templates = {row["template_key"]: row for row in await MarketingRepository(session).list_marketing_templates()}
    return {
        "enabled": automations_on(settings),
        "allowlist": settings.crm_marketing_automations,
        "marketing_emails": settings.crm_marketing_emails,
        "time_scale": settings.crm_time_scale,
        "automations": [
            {
                "key": a.key,
                "title": a.title,
                "running": enabled(a.key, automations_on(settings), settings.crm_marketing_automations),
                "stop_tags": sorted(a.stop_tags),
                "stop_intent": a.stop_intent,
                "then": a.then,
                "rows": [
                    {
                        "key": r.key,
                        "offset_hours": round(r.offset.total_seconds() / 3600, 2),
                        "action": r.action.value,
                        "message": r.message,
                        "branch": r.branch,
                        "copy_ready": bool(templates.get(r.message, {}).get("ready")) if r.action == Action.EMAIL else None,
                        "variants_ready": sorted(
                            k for k, t in templates.items() if r.branch and k.startswith(r.message + "_") and t.get("ready")
                        ),
                    }
                    for r in a.rows
                ],
            }
            for a in AUTOMATIONS.values()
        ],
    }


@router.get("/marketing/templates")
async def marketing_templates(
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_marketing_session),
) -> dict:
    rows = await MarketingRepository(session).list_marketing_templates()
    return {"expected": template_keys(), "templates": rows}


@router.put("/marketing/templates/{template_key}")
async def put_marketing_template(
    template_key: str,
    body: MarketingTemplateIn,
    admin: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_marketing_session),
) -> dict:
    """Write (or replace) one email's copy. ``ready=false`` keeps it a draft: automations skip it."""
    import re

    if not re.fullmatch(r"mkt_[a-z0-9_]{2,70}", template_key):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="key must look like mkt_warm_1[_variant]")
    await MarketingRepository(session).upsert_marketing_template(
        key=template_key,
        subject=body.subject,
        heading=body.heading,
        lines=body.lines,
        button_label=body.button_label,
        button_url=body.button_url,
        ready=body.ready,
        updated_by=str(getattr(admin, "email", None) or getattr(admin, "id", "") or "admin"),
    )
    return {"template_key": template_key, "ready": body.ready}


@router.get("/marketing/runs")
async def marketing_runs(
    automation: str | None = Query(default=None, max_length=40),
    run_status: str | None = Query(default=None, alias="status", max_length=20),
    limit: int = Query(default=100, ge=1, le=500),
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_marketing_session),
) -> list[dict]:
    return await MarketingRepository(session).list_marketing_runs(automation=automation, status=run_status, limit=limit)


@router.post("/marketing/runs/{workflow_id}/cancel")
async def cancel_marketing_run(
    workflow_id: str,
    _: AdminUser = Depends(_write),
    settings: Settings = Depends(get_settings),
) -> dict:
    if not workflow_id.startswith(("crm-mkt-", "crm-flow-")):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="not a marketing run")
    starter = await get_marketing_starter(settings)
    return {"workflow_id": workflow_id, "signalled": await starter.cancel_marketing(workflow_id)}


@router.get("/marketing/contact")
async def marketing_contact(
    email: str = Query(min_length=3, max_length=254),
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_marketing_session),
) -> dict:
    """One contact as the automations see it: tags, intent score, runs."""
    repo = MarketingRepository(session)
    key = email_key(email)
    contact = await repo.get_marketing_contact(key)
    if contact is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown contact")
    runs = await repo.list_marketing_runs(email_key=key, limit=100)
    return {
        "email": contact["email"],
        "lead_id": str(contact["lead_id"]) if contact.get("lead_id") else None,
        "tags": contact.get("tags") or [],
        "intent": await repo.intent_score(key, datetime.now(UTC) - WINDOW),
        "last_marketing_email_at": contact.get("last_marketing_email_at"),
        "runs": runs,
    }
