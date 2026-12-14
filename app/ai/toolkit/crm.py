"""CRM records (`/admin/crm/bitrix/*`): Sales Academy leads, deals and contacts in Bitrix24, the rep behind
them, pipelines and stages, and write-backs (a note on the timeline, a task for the rep).

The CRM is shared with other live campaigns: only Sales Academy records are served (`SalesAcademyCrm`),
anything else answers `forbidden`. Reads need `crm:read` (or `crm:write`), write-backs `crm:write`.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field

from app.ai.toolkit._sales import (
    CRM_RECORDS_READ,
    CRM_RECORDS_WRITE,
    crm_db,
    run,
    sales_academy_crm,
)
from app.ai.toolkit.base import Input, Risk, ToolContext, tool

Entity = Literal["lead", "deal"]


class RecordIn(Input):
    entity: Entity
    id: str = Field(min_length=1, max_length=20, pattern=r"^[0-9]+$", description="CRM (Bitrix) id")


class ContactIn(Input):
    contact_id: str = Field(min_length=1, max_length=20, pattern=r"^[0-9]+$")
    deal_id: str = Field(min_length=1, max_length=20, pattern=r"^[0-9]+$",
                         description="The Sales Academy deal the contact belongs to")


class LeadIdIn(Input):
    lead_id: str = Field(min_length=1, max_length=20, pattern=r"^[0-9]+$", description="Bitrix lead id")


class DealsIn(Input):
    status: list[str] = Field(default_factory=list, description="Stage ids to keep (empty = all)")
    limit: int = Field(default=20, ge=1, le=200)


class StagesIn(Input):
    kind: Entity = "deal"
    pipeline: str | None = Field(default=None, max_length=40, description="Default: the Sales Academy pipeline")


class UserIn(Input):
    user_id: str = Field(min_length=1, max_length=20, pattern=r"^[0-9]+$")


class NoIn(Input):
    pass


class NoteIn(RecordIn):
    text: str = Field(min_length=1, max_length=4000)


class TaskIn(RecordIn):
    title: str = Field(min_length=1, max_length=250)
    description: str = Field(default="", max_length=4000)
    deadline_hours: int = Field(default=24, ge=1, le=720)
    assignee_id: str | None = Field(default=None, max_length=20, description="Default: the record's rep")


@tool("crm.get", title="Open a CRM lead or deal", scopes=CRM_RECORDS_READ)
async def get(ctx: ToolContext, data: RecordIn) -> dict[str, Any]:
    """A Sales Academy lead or deal as the CRM holds it: stage, rep, amount, contact, UTM, custom fields and
    a link to open it in the CRM."""
    async with crm_db() as session:
        return await run(sales_academy_crm(session).get(data.entity, data.id))


@tool("crm.contact", title="Open a deal's contact", scopes=CRM_RECORDS_READ)
async def contact(ctx: ToolContext, data: ContactIn) -> dict[str, Any]:
    """The CRM contact of a Sales Academy deal (name, emails, phones, company)."""
    async with crm_db() as session:
        return await run(sales_academy_crm(session).contact(data.contact_id, deal_id=data.deal_id))


@tool("crm.deals_for_lead", title="Deals converted from a lead", scopes=CRM_RECORDS_READ)
async def deals_for_lead(ctx: ToolContext, data: LeadIdIn) -> list[dict[str, Any]]:
    """The CRM deals converted from a Sales Academy lead."""
    async with crm_db() as session:
        return await run(sales_academy_crm(session).deals_for_lead(data.lead_id))


@tool("crm.deals", title="Sales Academy deals in the CRM", scopes=CRM_RECORDS_READ)
async def deals(ctx: ToolContext, data: DealsIn) -> list[dict[str, Any]]:
    """Sales Academy deals as the CRM lists them (the pinned pipeline, or deals converted from our leads)."""
    async with crm_db() as session:
        return await run(sales_academy_crm(session).list_deals(statuses=data.status, limit=data.limit))


@tool("crm.pipelines", title="CRM pipelines", scopes=CRM_RECORDS_READ)
async def pipelines(ctx: ToolContext, data: NoIn) -> dict[str, Any]:
    """Deal pipelines in the CRM and which one is the Sales Academy pipeline (null = deals converted from
    our leads, whatever pipeline)."""
    async with crm_db() as session:
        return await run(sales_academy_crm(session).pipelines())


@tool("crm.stages", title="CRM stages", scopes=CRM_RECORDS_READ)
async def stages(ctx: ToolContext, data: StagesIn) -> list[dict[str, Any]]:
    """Lead statuses or deal stages of a pipeline as the CRM defines them (id, name, order, open/won/lost)."""
    async with crm_db() as session:
        return await run(sales_academy_crm(session).stages(data.kind, data.pipeline))


@tool("crm.user", title="CRM user (rep)", scopes=CRM_RECORDS_READ)
async def user(ctx: ToolContext, data: UserIn) -> dict[str, Any]:
    """A CRM user (usually the rep assigned to a lead or deal): name, email, phone, active."""
    async with crm_db() as session:
        return await run(sales_academy_crm(session).user(data.user_id))


@tool("crm.record_url", title="Link to a CRM record", scopes=CRM_RECORDS_READ)
async def record_url(ctx: ToolContext, data: RecordIn) -> dict[str, Any]:
    """The URL that opens a Sales Academy lead or deal in the CRM (to share with a rep)."""
    async with crm_db() as session:
        return await run(sales_academy_crm(session).record_url(data.entity, data.id))


@tool("crm.add_note", title="Add a note to a CRM lead or deal", scopes=CRM_RECORDS_WRITE, risk=Risk.WRITE)
async def add_note(ctx: ToolContext, data: NoteIn) -> dict[str, Any]:
    """Add a note to the timeline of a Sales Academy lead or deal (the rep sees it in the CRM). Write in the
    language the reps use (Arabic) unless told otherwise."""
    async with crm_db() as session:
        result = await run(sales_academy_crm(session).add_note(data.entity, data.id, data.text))
    ctx.record("crm.note_added", f"crm_{data.entity}", data.id, None,
               {"note_id": result.get("note_id"), "text": data.text[:200]})
    return result


@tool("crm.add_task", title="Create a task for the rep", scopes=CRM_RECORDS_WRITE, risk=Risk.WRITE)
async def add_task(ctx: ToolContext, data: TaskIn) -> dict[str, Any]:
    """Create a CRM task linked to a Sales Academy lead or deal, for its rep by default, due in
    `deadline_hours`."""
    async with crm_db() as session:
        result = await run(sales_academy_crm(session).add_task(
            data.entity, data.id, title=data.title, description=data.description,
            deadline_hours=data.deadline_hours, assignee_id=data.assignee_id))
    ctx.record("crm.task_added", f"crm_{data.entity}", data.id, None,
               {"task_id": result.get("task_id"), "title": data.title, "assignee_id": result.get("assignee_id")})
    return result
