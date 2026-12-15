"""`/admin/crm/bitrix`: Sales Academy CRM records (Bitrix24 today, any `CrmProvider`) for the dashboard and AI.

Reads need `crm:read` (or `crm:write`), write-backs (notes, tasks) `crm:write`. The CRM is shared with
other live campaigns: only Sales Academy leads and deals are served (`SalesAcademyCrm`); anything else
answers 403 without revealing the record.
"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import Settings, get_settings
from app.core.errors import IntegrationUnavailableError
from app.modules.identity import AdminUser, require_permissions
from app.modules.identity.domain.scopes import CRM_READ, CRM_WRITE, INTEGRATIONS_ADMIN
from app.modules.integrations.domain.errors import CrmCapabilityUnavailable, CrmError, CrmNotConfigured
from app.modules.integrations.infrastructure.registry import get_crm_provider
from app.modules.sales.application.admin_crm import OutOfScopeError, SalesAcademyCrm
from app.modules.sales.infrastructure.database import get_crm_session
from app.modules.sales.infrastructure.repositories import CrmRepository

router = APIRouter(prefix="/admin/crm/bitrix", tags=["Admin CRM records"])

_read = require_permissions(CRM_READ, CRM_WRITE)
_write = require_permissions(CRM_WRITE)

Entity = Literal["lead", "deal"]


def sales_academy_crm(session: AsyncSession, settings: Settings) -> SalesAcademyCrm:
    try:
        crm = get_crm_provider(settings)
    except (CrmNotConfigured, IntegrationUnavailableError) as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    return SalesAcademyCrm(CrmRepository(session), crm, settings)


async def _call(awaitable):  # noqa: ANN001, ANN202
    try:
        return await awaitable
    except OutOfScopeError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except CrmCapabilityUnavailable as exc:  # e.g. the webhook lacks a scope or admin rights
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except CrmError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


def _service(session: AsyncSession = Depends(get_crm_session), settings: Settings = Depends(get_settings)):
    return sales_academy_crm(session, settings)


@router.get("/pipelines")
async def pipelines(_: AdminUser = Depends(_read), crm: SalesAcademyCrm = Depends(_service)) -> dict:
    return await _call(crm.pipelines())


@router.get("/stages")
async def stages(
    kind: Entity = "deal",
    pipeline: Annotated[str | None, Query(max_length=40)] = None,
    _: AdminUser = Depends(_read),
    crm: SalesAcademyCrm = Depends(_service),
) -> list[dict]:
    return await _call(crm.stages(kind, pipeline))


@router.get("/users/{user_id}")
async def user(user_id: str, _: AdminUser = Depends(_read), crm: SalesAcademyCrm = Depends(_service)) -> dict:
    return await _call(crm.user(user_id))


@router.get("/deals")
async def deals(
    status_ids: Annotated[list[str] | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    _: AdminUser = Depends(_read),
    crm: SalesAcademyCrm = Depends(_service),
) -> list[dict]:
    """Sales Academy deals in the CRM (the pinned pipeline, or deals converted from our leads)."""
    return await _call(crm.list_deals(statuses=status_ids, limit=limit))


@router.get("/leads/{lead_id}/deals")
async def deals_for_lead(lead_id: str, _: AdminUser = Depends(_read), crm: SalesAcademyCrm = Depends(_service)) -> list[dict]:
    return await _call(crm.deals_for_lead(lead_id))


@router.get("/contacts/{contact_id}")
async def contact(
    contact_id: str,
    deal_id: Annotated[str, Query(description="The Sales Academy deal this contact belongs to")],
    _: AdminUser = Depends(_read),
    crm: SalesAcademyCrm = Depends(_service),
) -> dict:
    return await _call(crm.contact(contact_id, deal_id=deal_id))


# ------------------------------------------------------------------ CRM admin (before the generic record routes)

_admin = require_permissions(INTEGRATIONS_ADMIN)


class StageCreateIn(BaseModel):
    kind: Entity
    name: str = Field(min_length=1, max_length=100)
    pipeline: str | None = Field(default=None, max_length=10, pattern=r"^[0-9]+$")
    sort: int | None = Field(default=None, ge=1, le=100000)
    color: str | None = Field(default=None, pattern=r"^#[0-9A-Fa-f]{6}$")
    group: Literal["open", "lost"] = "open"


class StageUpdateIn(BaseModel):
    pipeline: str | None = Field(default=None, max_length=10, pattern=r"^[0-9]+$")
    name: str | None = Field(default=None, min_length=1, max_length=100)
    sort: int | None = Field(default=None, ge=1, le=100000)
    color: str | None = Field(default=None, pattern=r"^#[0-9A-Fa-f]{6}$")


class PipelineIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class ConvertIn(BaseModel):
    pipeline: str = Field(min_length=1, max_length=10, pattern=r"^[0-9]+$")
    stage_id: str | None = Field(default=None, max_length=50)
    title: str | None = Field(default=None, max_length=250)
    amount: float | None = Field(default=None, ge=0)
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")


class PipelineMoveIn(BaseModel):
    pipeline: str = Field(min_length=1, max_length=10, pattern=r"^[0-9]+$")
    stage_id: str | None = Field(default=None, max_length=50)


class FieldsIn(BaseModel):
    fields: dict = Field(min_length=1, max_length=40)


@router.get("/permissions")
async def permissions(_: AdminUser = Depends(_read), crm: SalesAcademyCrm = Depends(_service)) -> dict:
    """Scopes each Bitrix endpoint holds vs. what the backend needs, and outbound events received (7 days)."""
    return await _call(crm.permissions())


@router.get("/fields/{entity}")
async def fields(entity: Literal["lead", "deal", "contact"], _: AdminUser = Depends(_read),
                 crm: SalesAcademyCrm = Depends(_service)) -> list[dict]:
    return await _call(crm.fields(entity))


@router.post("/stages", status_code=status.HTTP_201_CREATED)
async def create_stage(body: StageCreateIn, _: AdminUser = Depends(_admin),
                       crm: SalesAcademyCrm = Depends(_service)) -> dict:
    """Add a lead status or deal stage in Bitrix (needs integrations:admin; lead statuses are shared)."""
    return await _call(crm.create_stage(body.kind, name=body.name, pipeline=body.pipeline, sort=body.sort,
                                        color=body.color, group=body.group))


@router.patch("/stages/{kind}/{stage_id}")
async def update_stage(kind: Entity, stage_id: str, body: StageUpdateIn, _: AdminUser = Depends(_admin),
                       crm: SalesAcademyCrm = Depends(_service)) -> dict:
    return await _call(crm.update_stage(kind, stage_id, pipeline=body.pipeline, name=body.name, sort=body.sort,
                                        color=body.color))


@router.delete("/stages/{kind}/{stage_id}")
async def delete_stage(kind: Entity, stage_id: str, pipeline: str | None = Query(default=None, pattern=r"^[0-9]+$"),
                       _: AdminUser = Depends(_admin), crm: SalesAcademyCrm = Depends(_service)) -> dict:
    """Only an empty, non-system stage that is not a No Answer rung."""
    return await _call(crm.delete_stage(kind, stage_id, pipeline=pipeline))


@router.post("/pipelines", status_code=status.HTTP_201_CREATED)
async def create_pipeline(body: PipelineIn, _: AdminUser = Depends(_admin),
                          crm: SalesAcademyCrm = Depends(_service)) -> dict:
    return await _call(crm.create_pipeline(body.name))


@router.patch("/pipelines/{pipeline_id}")
async def rename_pipeline(pipeline_id: str, body: PipelineIn, _: AdminUser = Depends(_admin),
                          crm: SalesAcademyCrm = Depends(_service)) -> dict:
    return await _call(crm.rename_pipeline(pipeline_id, body.name))


@router.post("/lead/{entity_id}/convert")
async def convert_lead(entity_id: str, body: ConvertIn, _: AdminUser = Depends(_write),
                       session: AsyncSession = Depends(get_crm_session), settings: Settings = Depends(get_settings)) -> dict:
    """Lead -> contact + deal in a pipeline/stage; lead -> CONVERTED. Repeating returns the same deal."""
    result = await _call(sales_academy_crm(session, settings).convert_lead(
        entity_id, pipeline=body.pipeline, stage_id=body.stage_id, title=body.title, amount=body.amount,
        currency=body.currency))
    if result.get("created"):
        result["woke"] = await _wake(session, settings, "deal", result["deal_id"])
    return result


@router.post("/deal/{entity_id}/pipeline")
async def move_deal_pipeline(entity_id: str, body: PipelineMoveIn, _: AdminUser = Depends(_write),
                             session: AsyncSession = Depends(get_crm_session),
                             settings: Settings = Depends(get_settings)) -> dict:
    result = await _call(sales_academy_crm(session, settings).move_deal_pipeline(
        entity_id, pipeline=body.pipeline, stage_id=body.stage_id))
    if result.get("changed"):
        result["woke"] = await _wake(session, settings, "deal", entity_id)
    return result


@router.patch("/contacts/{contact_id}")
async def update_contact(contact_id: str, body: FieldsIn, deal_id: str = Query(..., pattern=r"^[0-9]+$"),
                         _: AdminUser = Depends(_write), crm: SalesAcademyCrm = Depends(_service)) -> dict:
    return await _call(crm.update_contact(contact_id, body.fields, deal_id=deal_id))


@router.patch("/{entity}/{entity_id}")
async def update_record(entity: Entity, entity_id: str, body: FieldsIn, _: AdminUser = Depends(_write),
                        crm: SalesAcademyCrm = Depends(_service)) -> dict:
    """Edit a Sales Academy lead's or deal's details (neutral names, custom fields, writable UF_CRM_ codes)."""
    return await _call(crm.update_fields(entity, entity_id, body.fields))


@router.get("/{entity}/{entity_id}")
async def record(entity: Entity, entity_id: str, _: AdminUser = Depends(_read),
                 crm: SalesAcademyCrm = Depends(_service)) -> dict:
    return await _call(crm.get(entity, entity_id))


class NoteIn(BaseModel):
    text: str = Field(min_length=1, max_length=4000)


class TaskIn(BaseModel):
    title: str = Field(min_length=1, max_length=250)
    description: str = Field(default="", max_length=4000)
    deadline_hours: int = Field(default=24, ge=1, le=720)
    assignee_id: str | None = Field(default=None, max_length=20, description="Default: the record's rep")


@router.post("/{entity}/{entity_id}/notes", status_code=status.HTTP_201_CREATED)
async def add_note(entity: Entity, entity_id: str, body: NoteIn, _: AdminUser = Depends(_write),
                   crm: SalesAcademyCrm = Depends(_service)) -> dict:
    return await _call(crm.add_note(entity, entity_id, body.text))


@router.post("/{entity}/{entity_id}/tasks", status_code=status.HTTP_201_CREATED)
async def add_task(entity: Entity, entity_id: str, body: TaskIn, _: AdminUser = Depends(_write),
                   crm: SalesAcademyCrm = Depends(_service)) -> dict:
    return await _call(crm.add_task(entity, entity_id, title=body.title, description=body.description,
                                    deadline_hours=body.deadline_hours, assignee_id=body.assignee_id))



class MoveIn(BaseModel):
    status_id: str = Field(min_length=1, max_length=50, description="Lead status / deal stage id (see /stages)")


async def _wake(session: AsyncSession, settings: Settings, entity: str, entity_id: str) -> str | None:
    from app.modules.sales.application.journey_control import wake_after_move
    from app.modules.sales.infrastructure.temporal import LazyCrmStarter

    try:
        return await wake_after_move(CrmRepository(session), LazyCrmStarter(settings), entity, entity_id)
    except Exception:  # noqa: BLE001 - the CRM's outbound webhook and the reconciler wake it anyway
        return None


@router.post("/{entity}/{entity_id}/move")
async def move(entity: Entity, entity_id: str, body: MoveIn, _: AdminUser = Depends(_write),
               session: AsyncSession = Depends(get_crm_session), settings: Settings = Depends(get_settings)) -> dict:
    """Move a Sales Academy lead to a status or a deal to a stage; its journey reacts right away."""
    result = await _call(sales_academy_crm(session, settings).move(entity, entity_id, body.status_id))
    if result["changed"]:
        result["woke"] = await _wake(session, settings, entity, entity_id)
    return result


@router.post("/lead/{entity_id}/no-answer")
async def no_answer(entity_id: str, _: AdminUser = Depends(_write),
                    session: AsyncSession = Depends(get_crm_session), settings: Settings = Depends(get_settings)) -> dict:
    """The call was not answered: lead -> No Answer 1. The journey sends the WhatsApp and runs the ladder."""
    result = await _call(sales_academy_crm(session, settings).mark_no_answer(entity_id))
    if result["changed"]:
        result["woke"] = await _wake(session, settings, "lead", entity_id)
    return result

__all__ = ["router", "sales_academy_crm"]
