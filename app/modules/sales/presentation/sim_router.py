"""Bitrix simulator controls (``CRM_BITRIX_MODE=simulate`` only): play the sales rep.

Each change updates the simulated portal record, then delivers the same outbound-webhook
event Bitrix would send (form-encoded ``event=ONCRMLEADUPDATE&data[FIELDS][ID]=…``) through
the real parser and router, so inbound-event dedupe and journey routing are exercised too.
Every endpoint answers 404 when the simulator is off.
"""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import Settings, get_settings
from app.modules.identity import AdminUser, require_permissions
from app.modules.identity.domain.scopes import SALES_READ as ADMIN_MARKETING_READ, SALES_WRITE as ADMIN_MARKETING_WRITE
from app.modules.integrations.infrastructure.bitrix.provider import BitrixCrmProvider
from app.modules.integrations.infrastructure.registry import crm_provider_name, get_crm_provider
from app.modules.sales.application.services import (
    CrmEventService,
    CrmRouter,
)
from app.modules.integrations.infrastructure.bitrix.client import BitrixError
from app.modules.integrations.infrastructure.bitrix.simulator import (
    DEAL_STAGES,
    LEAD_STATUSES,
    SimulatedBitrixAdapter,
    portal_time,
)
from app.modules.sales.infrastructure.database import get_crm_session
from app.modules.sales.infrastructure.repositories import CrmRepository
from app.modules.sales.infrastructure.temporal import LazyCrmStarter

router = APIRouter(prefix="/admin/crm/sim", tags=["Admin CRM simulator"])

_read = require_permissions(ADMIN_MARKETING_READ, ADMIN_MARKETING_WRITE)
_write = require_permissions(ADMIN_MARKETING_WRITE)

MEETING_SCHEDULED = "UC_GXBGJR"
MEETING_DONE = "UC_MEETDONE"
MEETING_MISSED = "UC_JJYS0W"


class StatusIn(BaseModel):
    status_id: str = Field(min_length=1, max_length=50)


class StageIn(BaseModel):
    stage_id: str = Field(min_length=1, max_length=50)


class MeetingIn(BaseModel):
    at: datetime = Field(description="Meeting start (ISO 8601 with offset)")
    meet_link: str | None = Field(default=None, max_length=500)
    set_status: bool = Field(default=True, description="Also move the lead to Meeting Scheduled")


class FieldsIn(BaseModel):
    fields: dict[str, Any]


def _provider(settings: Settings) -> BitrixCrmProvider:
    """The simulator-backed provider; this router plays the Bitrix portal, so it is Bitrix-shaped."""
    if crm_provider_name(settings) != "simulator":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CRM simulator is off (CRM_PROVIDER)")
    provider = get_crm_provider(settings)
    assert isinstance(provider, BitrixCrmProvider) and isinstance(provider.dialect, SimulatedBitrixAdapter)
    return provider


def _sim(settings: Settings) -> SimulatedBitrixAdapter:
    return _provider(settings).dialect  # type: ignore[return-value]


async def _emit(session: AsyncSession, settings: Settings, event: str, entity_id: int) -> str:
    """Deliver the outbound-webhook event Bitrix would send for this change."""
    body = urlencode(
        {
            "event": event,
            "data[FIELDS][ID]": str(entity_id),
            "ts": str(time.time_ns()),
            "auth[domain]": settings.bitrix24_domain,
            "auth[application_token]": settings.bitrix24_outbound_token or "simulated",
        }
    ).encode()
    if not settings.crm_enabled:
        return "disabled"
    provider = _provider(settings)
    events = provider.parse_webhook(body)
    if not events:
        return "ignored"
    repo = CrmRepository(session)
    crm_router = CrmRouter(repo, provider, LazyCrmStarter(settings), settings)
    return await CrmEventService(repo, crm_router).receive(events[0])


async def _lead_or_404(sim: SimulatedBitrixAdapter, lead_id: int) -> dict[str, Any]:
    record = await sim.store.get("lead", lead_id)
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Simulated lead not found")
    return record


async def _update_lead(
    session: AsyncSession, settings: Settings, sim: SimulatedBitrixAdapter, lead_id: int, fields: dict[str, Any]
) -> dict[str, Any]:
    await _lead_or_404(sim, lead_id)
    await sim.update_lead(lead_id, fields)
    routed = await _emit(session, settings, "ONCRMLEADUPDATE", lead_id)
    return {"lead": await sim.store.get("lead", lead_id), "event": "ONCRMLEADUPDATE", "routed": routed}


# --------------------------------------------------------------------------- reads


@router.get("/catalog")
async def catalog(_: AdminUser = Depends(_read), settings: Settings = Depends(get_settings)) -> dict:
    """Simulated statuses/stages and the fields the journeys read."""
    _sim(settings)
    return {
        "lead_statuses": [{"id": s, "name": n} for s, n, _, _ in LEAD_STATUSES],
        "deal_stages": [{"id": s, "name": n} for s, n, _, _ in DEAL_STAGES],
        "fields": {
            "lead_meeting": settings.crm_lead_meeting_field,
            "deal_meeting": settings.crm_meeting_field,
            "meeting_link": settings.crm_meeting_link_field,
            "tags": settings.crm_tags_field,
            "booking_link": settings.crm_booking_link_field,
        },
        "next": "POST /admin/crm/stages/sync once, so the stage map knows the simulated statuses",
    }


@router.get("/records/{entity}")
async def records(
    entity: str,
    _: AdminUser = Depends(_read),
    settings: Settings = Depends(get_settings),
) -> list[dict[str, Any]]:
    """lead | deal | contact | task | comment | activity | status"""
    return await _sim(settings).records(entity)


@router.get("/calls")
async def calls(
    limit: int = Query(default=100, ge=1, le=1000),
    _: AdminUser = Depends(_read),
    settings: Settings = Depends(get_settings),
) -> list[dict[str, Any]]:
    """Every simulated REST call, newest first (what would have been sent to Bitrix)."""
    return await _sim(settings).store.calls(limit)


@router.post("/reset")
async def reset(
    confirm: bool = Body(default=False, embed=True),
    _: AdminUser = Depends(_write),
    settings: Settings = Depends(get_settings),
) -> dict[str, str]:
    """Wipe the simulated portal. Journeys of simulated leads then read them as deleted and end."""
    if not confirm:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='Send {"confirm": true}')
    await _sim(settings).store.reset()
    return {"status": "reset"}


# --------------------------------------------------------------------------- the rep's actions (lead)


@router.post("/leads/{lead_id}/status")
async def set_lead_status(
    lead_id: int,
    body: StatusIn,
    _: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    return await _update_lead(session, settings, _sim(settings), lead_id, {"STATUS_ID": body.status_id})


@router.post("/leads/{lead_id}/meeting")
async def book_meeting(
    lead_id: int,
    body: MeetingIn,
    _: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Book (or move) the discovery meeting: what the rep's booking writes into the lead."""
    if not settings.crm_lead_meeting_field:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Set CRM_LEAD_MEETING_FIELD first")
    if body.at.tzinfo is None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="`at` needs a UTC offset")
    fields: dict[str, Any] = {settings.crm_lead_meeting_field: portal_time(body.at)}
    if body.meet_link and settings.crm_meeting_link_field:
        fields[settings.crm_meeting_link_field] = body.meet_link
    if body.set_status:
        fields["STATUS_ID"] = MEETING_SCHEDULED
    result = await _update_lead(session, settings, _sim(settings), lead_id, fields)
    if body.meet_link and not settings.crm_meeting_link_field:
        result["warning"] = "CRM_MEETING_LINK_FIELD is not set: the Meet link was not stored"
    return result


@router.post("/leads/{lead_id}/attended")
async def mark_attended(
    lead_id: int,
    convert: bool = Query(default=False, description="Convert to a deal (Good Lead) instead of Meeting Done"),
    _: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    sim = _sim(settings)
    if not convert:
        return await _update_lead(session, settings, sim, lead_id, {"STATUS_ID": MEETING_DONE})
    return await _convert(session, settings, sim, lead_id)


@router.post("/leads/{lead_id}/no-show")
async def mark_no_show(
    lead_id: int,
    _: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    return await _update_lead(session, settings, _sim(settings), lead_id, {"STATUS_ID": MEETING_MISSED})


@router.post("/leads/{lead_id}/convert")
async def convert_lead(
    lead_id: int,
    _: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    return await _convert(session, settings, _sim(settings), lead_id)


async def _convert(session: AsyncSession, settings: Settings, sim: SimulatedBitrixAdapter, lead_id: int) -> dict:
    await _lead_or_404(sim, lead_id)
    deal_id = await sim.convert_lead(lead_id, category_id=settings.crm_deal_category_id or 0)
    lead_routed = await _emit(session, settings, "ONCRMLEADUPDATE", lead_id)
    deal_routed = await _emit(session, settings, "ONCRMDEALADD", deal_id)
    return {"lead_id": lead_id, "deal_id": deal_id, "routed": {"lead": lead_routed, "deal": deal_routed}}


@router.delete("/leads/{lead_id}")
async def delete_lead(
    lead_id: int,
    _: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """The rep deletes the lead (Bitrix sends ONCRMLEADDELETE; later reads answer "Not found")."""
    sim = _sim(settings)
    await _lead_or_404(sim, lead_id)
    await sim.store.delete("lead", lead_id)
    routed = await _emit(session, settings, "ONCRMLEADDELETE", lead_id)
    return {"lead_id": lead_id, "event": "ONCRMLEADDELETE", "routed": routed}


@router.post("/leads/{lead_id}/fields")
async def set_lead_fields(
    lead_id: int,
    body: FieldsIn,
    _: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    return await _update_lead(session, settings, _sim(settings), lead_id, body.fields)


# --------------------------------------------------------------------------- deals


@router.post("/deals/{deal_id}/stage")
async def set_deal_stage(
    deal_id: int,
    body: StageIn,
    _: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    return await _update_deal(session, settings, deal_id, {"STAGE_ID": body.stage_id})


@router.post("/deals/{deal_id}/fields")
async def set_deal_fields(
    deal_id: int,
    body: FieldsIn,
    _: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    return await _update_deal(session, settings, deal_id, body.fields)


async def _update_deal(session: AsyncSession, settings: Settings, deal_id: int, fields: dict[str, Any]) -> dict:
    sim = _sim(settings)
    try:
        await sim.update_deal(deal_id, fields)
    except BitrixError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Simulated deal not found") from exc
    routed = await _emit(session, settings, "ONCRMDEALUPDATE", deal_id)
    return {"deal": await sim.store.get("deal", deal_id), "event": "ONCRMDEALUPDATE", "routed": routed}
