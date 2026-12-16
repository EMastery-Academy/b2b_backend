"""The editable sales journeys (``/admin/crm/journeys``): application/journey_flows.py.

Same draft / publish / version contract as the marketing flows (``/admin/crm/flows``), so the dashboard
uses one builder for both.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, Field
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import Settings, get_settings
from app.modules.identity import AdminUser, require_permissions
from app.modules.identity.domain.scopes import SALES_READ, SALES_WRITE
from app.modules.sales.application.journey_flows import JourneyDesk, JourneyError, published_email_keys
from app.modules.sales.infrastructure.database import get_crm_session
from app.modules.sales.infrastructure.journey_repository import JourneyRepository

router = APIRouter(prefix="/admin/crm/journeys", tags=["Admin CRM journeys"])
_read = require_permissions(SALES_READ, SALES_WRITE)
_write = require_permissions(SALES_WRITE)
KEY = Path(pattern=r"^[a-z_]{2,40}$")
MAX_GRAPH_BYTES = 256 * 1024


class DraftIn(BaseModel):
    graph: dict[str, Any]
    base_revision: int = Field(ge=0)


class PublishIn(BaseModel):
    base_revision: int = Field(ge=0)
    note: str | None = Field(default=None, max_length=300)


class RevisionIn(BaseModel):
    base_revision: int = Field(ge=0)


class EnabledIn(BaseModel):
    enabled: bool


class SimulateIn(BaseModel):
    graph: dict[str, Any] | None = None  # default: the saved draft
    moved: bool = False
    level: int = Field(default=1, ge=1, le=3, description="No answer: which attempt")
    is_deal: bool = False
    meeting_in_hours: float = Field(default=72, ge=0, le=24 * 90)
    tags: list[str] = Field(default_factory=list, max_length=20)


async def desk(session: AsyncSession, settings: Settings) -> JourneyDesk:
    return JourneyDesk(JourneyRepository(session), settings, published_emails=await published_email_keys())


async def run(call):  # noqa: ANN001, ANN201
    try:
        return await call
    except JourneyError as exc:
        code = {"not_found": 404, "invalid": 422}.get(exc.code, 409)
        detail: dict[str, Any] = {"code": exc.code, "message": str(exc), "errors": exc.issues}
        if exc.current is not None:
            detail["current_revision"] = exc.current
        raise HTTPException(code, detail) from None


def _check_size(graph: dict[str, Any]) -> None:
    if len(json.dumps(graph, ensure_ascii=False)) > MAX_GRAPH_BYTES:
        raise HTTPException(413, "the journey is too large")
    if not isinstance(graph.get("nodes"), list) or not isinstance(graph.get("edges", []), list):
        raise HTTPException(422, {"message": "graph needs node and link lists", "errors": []})


def _who(admin: AdminUser) -> str | None:
    return getattr(admin, "email", None)


@router.get("")
async def list_journeys(_: AdminUser = Depends(_read), session: AsyncSession = Depends(get_crm_session),
                        settings: Settings = Depends(get_settings)) -> dict:
    """The eight journeys: when each starts and stops, on/off, whether staff changed it, customers in it now.
    ``active`` false = the kill switch is off and the fixed sequences run instead."""
    return {"active": bool(settings.crm_matrix_only and settings.crm_journey_flows_enabled),
            "journeys": await (await desk(session, settings)).list()}


@router.get("/catalog")
async def journey_catalog(_: AdminUser = Depends(_read), session: AsyncSession = Depends(get_crm_session),
                          settings: Settings = Depends(get_settings)) -> dict:
    """What a journey's steps can use: step types, emails, WhatsApp messages (with text), tags."""
    return (await desk(session, settings)).catalog()


@router.get("/{key}")
async def get_journey(key: str = KEY, _: AdminUser = Depends(_read), session: AsyncSession = Depends(get_crm_session),
                      settings: Settings = Depends(get_settings)) -> dict:
    """One journey: the draft being edited, the graph customers get now, and the draft's problems."""
    return await run((await desk(session, settings)).get(key))


@router.put("/{key}/draft")
async def save_journey_draft(body: DraftIn, key: str = KEY, admin: AdminUser = Depends(_write),
                             session: AsyncSession = Depends(get_crm_session),
                             settings: Settings = Depends(get_settings)) -> dict:
    """Save the draft (409 when someone else saved meanwhile). Customers are not affected until it is published."""
    _check_size(body.graph)
    return await run((await desk(session, settings)).save(key, body.graph, base_revision=body.base_revision, by=_who(admin)))


@router.post("/{key}/publish")
async def publish_journey(body: PublishIn, key: str = KEY, admin: AdminUser = Depends(_write),
                          session: AsyncSession = Depends(get_crm_session),
                          settings: Settings = Depends(get_settings)) -> dict:
    """Customers who enter the journey from now on get the draft; those already in it finish the old version."""
    version = await run((await desk(session, settings)).publish(
        key, base_revision=body.base_revision, by=_who(admin), note=body.note))
    return {"published_version": version}


@router.post("/{key}/reset")
async def reset_journey(body: RevisionIn, key: str = KEY, admin: AdminUser = Depends(_write),
                        session: AsyncSession = Depends(get_crm_session),
                        settings: Settings = Depends(get_settings)) -> dict:
    """Back to the built-in journey at once. Published versions stay in the history."""
    return await run((await desk(session, settings)).reset(key, base_revision=body.base_revision, by=_who(admin)))


@router.post("/{key}/enabled")
async def switch_journey(body: EnabledIn, key: str = KEY, admin: AdminUser = Depends(_write),
                         session: AsyncSession = Depends(get_crm_session),
                         settings: Settings = Depends(get_settings)) -> dict:
    """Turn a journey on or off. Off: nobody enters it, and customers in it stop before their next message."""
    await run((await desk(session, settings)).set_enabled(key, body.enabled, by=_who(admin)))
    return {"enabled": body.enabled}


@router.get("/{key}/versions")
async def journey_versions(key: str = KEY, _: AdminUser = Depends(_read), session: AsyncSession = Depends(get_crm_session),
                           settings: Settings = Depends(get_settings)) -> list[dict]:
    return await run((await desk(session, settings)).versions(key))


@router.get("/{key}/versions/{version}")
async def journey_version(key: str = KEY, version: int = Path(ge=0), _: AdminUser = Depends(_read),
                          session: AsyncSession = Depends(get_crm_session),
                          settings: Settings = Depends(get_settings)) -> dict:
    """One version's graph (0 = built in)."""
    return {"version": version, "graph": await run((await desk(session, settings)).version(key, version))}


@router.post("/{key}/restore/{version}")
async def restore_journey(body: RevisionIn, key: str = KEY, version: int = Path(ge=0), admin: AdminUser = Depends(_write),
                          session: AsyncSession = Depends(get_crm_session),
                          settings: Settings = Depends(get_settings)) -> dict:
    """Copy a version (0 = built in) into the draft."""
    return await run((await desk(session, settings)).restore(
        key, version, base_revision=body.base_revision, by=_who(admin)))


@router.post("/{key}/simulate")
async def simulate_journey(body: SimulateIn, key: str = KEY, _: AdminUser = Depends(_read),
                           session: AsyncSession = Depends(get_crm_session),
                           settings: Settings = Depends(get_settings)) -> dict:
    """Dry run for a customer who never answers: each step and its hour. Nothing is sent."""
    if body.graph is not None:
        _check_size(body.graph)
    return await run((await desk(session, settings)).simulate(key, **body.model_dump()))


@router.get("/{key}/runs")
async def journey_runs(key: str = KEY, limit: int = Query(default=50, ge=1, le=200), _: AdminUser = Depends(_read),
                       session: AsyncSession = Depends(get_crm_session),
                       settings: Settings = Depends(get_settings)) -> list[dict]:
    """Customers in this journey, newest activity first: where each one is and why it stopped."""
    return await run((await desk(session, settings)).runs(key, limit=limit))
