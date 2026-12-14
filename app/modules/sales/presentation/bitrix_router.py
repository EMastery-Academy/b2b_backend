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
from app.modules.identity.domain.scopes import CRM_READ, CRM_WRITE
from app.modules.integrations.domain.errors import CrmError, CrmNotConfigured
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
