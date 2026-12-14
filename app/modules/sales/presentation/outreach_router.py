"""Emails the team sends on purpose (``application/outreach.py``).

- ``POST /admin/crm/emails/{key}/send``      one keyed email to one lead (or one address); dry run by default
- ``GET  /admin/crm/campaigns/email/keys``   emails a segment campaign may send
- ``POST /admin/crm/campaigns/email``        a campaign to a lead segment; dry run (count, sample, exclusions) by default
- ``GET  /admin/crm/campaigns/runs``         campaign runs (webinar included) with outcomes
- ``GET  /admin/crm/campaigns/runs/{id}``    one run's per-recipient log
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, status
from pydantic import BaseModel, Field, model_validator
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import Settings, get_settings
from app.modules.identity import AdminUser, require_permissions
from app.modules.identity.application.services import AuditService
from app.modules.identity.domain.scopes import CAMPAIGNS_SEND, SALES_READ, SALES_WRITE
from app.modules.identity.presentation.dependencies import get_audit_service
from app.modules.sales.application.outreach import AudienceFilters, EmailOutreachService, campaign_keys
from app.modules.sales.infrastructure.database import get_crm_session

router = APIRouter(prefix="/admin/crm", tags=["Admin CRM outreach"])

_send = require_permissions(SALES_WRITE)
_campaign = require_permissions(CAMPAIGNS_SEND)
_runs = require_permissions(SALES_READ, SALES_WRITE, CAMPAIGNS_SEND)

Key = Annotated[str, Path(pattern=r"^[a-z][a-z0-9_]{1,79}$")]


class LeadSendIn(BaseModel):
    lead_id: UUID | None = None
    email: str | None = Field(default=None, max_length=254)
    ctx: dict[str, Any] = Field(default_factory=dict, description="Extra template values (e.g. links, lines)")
    dry_run: bool = True

    @model_validator(mode="after")
    def _one_target(self) -> LeadSendIn:
        if (self.lead_id is None) == (self.email is None):
            raise ValueError("give exactly one of lead_id or email")
        return self


class AudienceIn(BaseModel):
    tag: str | None = Field(default=None, max_length=40)
    segment: str | None = Field(default=None, pattern=r"^S[0-9]{2}$")
    segment_tag: str | None = Field(default=None, max_length=60)
    funnel: str | None = Field(default=None, max_length=20)
    stage: str | None = Field(default=None, max_length=40)
    source: str | None = Field(default=None, max_length=40)
    status: str | None = Field(default=None, max_length=20)
    utm_source: str | None = Field(default=None, max_length=200)
    country_code: str | None = Field(default=None, min_length=2, max_length=2)
    assigned_user_id: int | None = None
    q: str | None = Field(default=None, max_length=120)
    created_from: date | None = None
    created_to: date | None = None
    exclude_tags: list[str] = Field(default_factory=list, max_length=20)

    def filters(self) -> AudienceFilters:
        return AudienceFilters(**self.model_dump())


class CampaignIn(BaseModel):
    template_key: str = Field(pattern=r"^[a-z][a-z0-9_]{1,79}$")
    audience: AudienceIn
    campaign_id: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9-]{2,60}$",
                                    description="Required to send; a campaign id runs once")
    ctx: dict[str, Any] = Field(default_factory=dict)
    dry_run: bool = True


def _who(admin: AdminUser) -> str:
    return str(admin.email or admin.admin_user_id)


@router.post("/emails/{key}/send")
async def send_email_to_lead(
    key: Key,
    body: LeadSendIn,
    admin: AdminUser = Depends(_send),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
    audit: AuditService = Depends(get_audit_service),
) -> dict[str, Any]:
    """Dry run (default): who receives it and whether the send rules let it through. Otherwise sends
    it through the journeys' guarded step (lead timeline, Bitrix comment, ActiveCampaign event)."""
    service = EmailOutreachService(session, settings)
    if body.dry_run:
        return {"dry_run": True, **await service.plan_lead_send(key, lead_id=body.lead_id, email=body.email)}
    result = await service.send_to_lead(key, lead_id=body.lead_id, email=body.email, ctx=body.ctx, by=_who(admin))
    await audit.record(actor=admin, action="crm.email_sent", entity_type="lead" if body.lead_id else "email",
                       entity_id=body.lead_id or result["to"],
                       after={"key": key, "status": result["status"], "to": result["to"]})
    return {"dry_run": False, **result}


@router.get("/campaigns/email/keys")
async def campaign_email_keys(_: AdminUser = Depends(_runs)) -> dict[str, list[str]]:
    return {"keys": campaign_keys()}


@router.post("/campaigns/email", status_code=status.HTTP_200_OK)
async def email_campaign(
    body: CampaignIn,
    admin: AdminUser = Depends(_campaign),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
    audit: AuditService = Depends(get_audit_service),
) -> dict[str, Any]:
    """Dry run (default): matched leads, who would receive it (masked sample), why the rest are left
    out and how many days the daily cap needs. ``dry_run=false`` + ``campaign_id`` starts the run."""
    service = EmailOutreachService(session, settings)
    filters = body.audience.filters()
    if body.dry_run:
        plan = await service.plan_campaign(body.template_key, filters)
        return {"dry_run": True, "template_key": body.template_key, **plan.summary()}
    if not body.campaign_id:
        from app.core.errors import ValidationError

        raise ValidationError("campaign_id is required to send")
    result = await service.start_campaign(body.campaign_id, body.template_key, filters, body.ctx, by=_who(admin))
    await audit.record(actor=admin, action="crm.email_campaign_started", entity_type="campaign",
                       entity_id=body.campaign_id,
                       after={"key": body.template_key, "audience": filters.to_json(), "sendable": result["sendable"]})
    return {"dry_run": False, "template_key": body.template_key, **result}


@router.get("/campaigns/runs")
async def campaign_runs(
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    _: AdminUser = Depends(_runs),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return {"items": await EmailOutreachService(session, settings).campaign_runs(limit=limit)}


@router.get("/campaigns/runs/{campaign_id}")
async def campaign_run(
    campaign_id: Annotated[str, Path(pattern=r"^[a-z0-9][a-z0-9-]{2,80}$")],
    _: AdminUser = Depends(_runs),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return await EmailOutreachService(session, settings).campaign_run(campaign_id)
