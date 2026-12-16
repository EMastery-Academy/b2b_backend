"""CRM records (`/admin/crm/bitrix/*`): Sales Academy leads, deals and contacts in Bitrix24, the rep behind
them, pipelines and stages, and write-backs (a note on the timeline, a task for the rep).

Moves: `crm_move` puts a lead in a status or a deal in a stage (the journey reacts at once, like after a
rep's move); `crm_mark_no_answer` starts the no-answer ladder (No Answer 1 -> WhatsApp -> 24 h -> No Answer 2
-> 7 days -> «متردد / Nurturing»).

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


class MoveIn(RecordIn):
    status_id: str = Field(min_length=1, max_length=50,
                           description="Target lead status / deal stage id: read crm_stages (kind, pipeline) first")


async def _wake(entity: str, entity_id: str) -> str | None:
    from app.core.config import get_settings
    from app.modules.sales.application.journey_control import wake_after_move
    from app.modules.sales.infrastructure.repositories import CrmRepository
    from app.modules.sales.infrastructure.temporal import LazyCrmStarter

    try:
        async with crm_db() as session:
            return await wake_after_move(CrmRepository(session), LazyCrmStarter(get_settings()), entity, entity_id)
    except Exception:  # noqa: BLE001 - the CRM's outbound webhook and the reconciler wake it anyway
        return None


@tool("crm.move", title="Move a lead or deal to a stage", scopes=CRM_RECORDS_WRITE, risk=Risk.WRITE)
async def move(ctx: ToolContext, data: MoveIn) -> dict[str, Any]:
    """Move a Sales Academy lead to a lead status, or a deal to a stage of its pipeline, in the CRM. The lead
    or deal journey reacts right away, exactly as when a rep moves it (e.g. a deal to the quote stage sends the
    proposal; a lead to No Answer 1 sends the «حاولنا نتواصل معك» WhatsApp; a lead to «متردد / Nurturing» starts
    the nurture emails). Read `crm_stages` for valid ids. Tell the user what the move will trigger first."""
    async with crm_db() as session:
        result = await run(sales_academy_crm(session).move(data.entity, data.id, data.status_id))
    if result["changed"]:
        result["woke"] = await _wake(data.entity, data.id)
        ctx.record("crm.moved", f"crm_{data.entity}", data.id, {"status": result["from"]}, {"status": result["to"]})
    return result


@tool("crm.mark_no_answer", title="Customer did not answer the call", scopes=CRM_RECORDS_WRITE, risk=Risk.WRITE)
async def mark_no_answer(ctx: ToolContext, data: LeadIdIn) -> dict[str, Any]:
    """The rep called and the customer did not pick up: move the Sales Academy lead to No Answer 1. The journey
    then sends the WhatsApp «حاولنا نتواصل معك…», moves the lead to No Answer 2 after 24 hours without an
    answer (same WhatsApp), and to «متردد / Nurturing» 7 days later (nurture emails + SA-Nurture retargeting
    audience). Does nothing when the lead is already in a No Answer status."""
    async with crm_db() as session:
        result = await run(sales_academy_crm(session).mark_no_answer(data.lead_id))
    if result["changed"]:
        result["woke"] = await _wake("lead", data.lead_id)
        ctx.record("crm.moved", "crm_lead", data.lead_id, {"status": result["from"]}, {"status": result["to"]})
    return result


# ------------------------------------------------------------------ record edits and pipeline moves


class FieldsIn(Input):
    entity: Literal["lead", "deal", "contact"]


@tool("crm.fields", title="Fields of a lead, deal or contact", scopes=CRM_RECORDS_READ)
async def fields(ctx: ToolContext, data: FieldsIn) -> list[dict[str, Any]]:
    """Every CRM field of the entity: its Bitrix code, the neutral `name` the update tools accept (when
    there is one), title, type, writable and multiple. Read it before `crm_update_record` to pick fields."""
    async with crm_db() as session:
        return await run(sales_academy_crm(session).fields(data.entity))


FIELDS_HELP = ('Neutral names: title, first_name, last_name, company, position, comments, emails [list], '
               'phones [list], website, assignee_id, source_id, source_description, amount, currency, '
               'country_code (lead); title, comments, assignee_id, amount, currency, source_id, '
               'source_description, contact_id (deal). Also custom fields by their key (meeting_at, '
               'meeting_link …) or a writable UF_CRM_* code from crm_fields. emails/phones replace the list.')


class UpdateRecordIn(RecordIn):
    fields: dict[str, Any] = Field(min_length=1, max_length=40, description=FIELDS_HELP)


@tool("crm.update_record", title="Edit a lead's or deal's details", scopes=CRM_RECORDS_WRITE, risk=Risk.WRITE)
async def update_record(ctx: ToolContext, data: UpdateRecordIn) -> dict[str, Any]:
    """Change details of a Sales Academy lead or deal in the CRM (name, company, phones, emails, rep,
    amount, comments, custom fields). Status and pipeline are not set here: use `crm_move` /
    `crm_move_pipeline`. A lead's copy in the backend follows at once (lists, MCP answers, messages)."""
    async with crm_db() as session:
        result = await run(sales_academy_crm(session).update_fields(data.entity, data.id, data.fields))
    ctx.record("crm.updated", f"crm_{data.entity}", data.id, None, {"fields": result["changed"]})
    return result


class UpdateContactIn(ContactIn):
    fields: dict[str, Any] = Field(min_length=1, max_length=20,
                                   description="first_name, last_name, position, comments, emails, phones, "
                                               "assignee_id, or a writable UF_CRM_* code")


@tool("crm.update_contact", title="Edit a deal's contact", scopes=CRM_RECORDS_WRITE, risk=Risk.WRITE)
async def update_contact(ctx: ToolContext, data: UpdateContactIn) -> dict[str, Any]:
    """Change the contact person of a Sales Academy deal (reachable only through that deal)."""
    async with crm_db() as session:
        result = await run(sales_academy_crm(session).update_contact(data.contact_id, data.fields,
                                                                     deal_id=data.deal_id))
    ctx.record("crm.updated", "crm_contact", data.contact_id, None, {"fields": result["changed"]})
    return result


class ConvertIn(LeadIdIn):
    pipeline: str = Field(min_length=1, max_length=10, pattern=r"^[0-9]+$", description="Deal pipeline id (crm_pipelines)")
    stage_id: str | None = Field(default=None, max_length=50, description="Default: the pipeline's first open stage")
    title: str | None = Field(default=None, max_length=250, description="Default: the company name")
    amount: float | None = Field(default=None, ge=0)
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")


@tool("crm.convert_lead", title="Convert a lead into a deal", scopes=CRM_RECORDS_WRITE, risk=Risk.WRITE)
async def convert_lead(ctx: ToolContext, data: ConvertIn) -> dict[str, Any]:
    """Turn a Sales Academy lead into a deal in a chosen pipeline and stage (a contact is created from the
    lead), and set the lead to «Good Lead» (CONVERTED). The deal journey starts like after a rep's
    conversion. Safe to repeat: a lead that already has a deal returns that deal."""
    async with crm_db() as session:
        result = await run(sales_academy_crm(session).convert_lead(
            data.lead_id, pipeline=data.pipeline, stage_id=data.stage_id, title=data.title, amount=data.amount,
            currency=data.currency))
    if result.get("created"):
        result["woke"] = await _wake("deal", result["deal_id"])
        ctx.record("crm.converted", "crm_lead", data.lead_id, None,
                   {"deal_id": result["deal_id"], "pipeline": result["pipeline"], "stage": result["stage_id"]})
    return result


class MovePipelineIn(Input):
    deal_id: str = Field(min_length=1, max_length=20, pattern=r"^[0-9]+$")
    pipeline: str = Field(min_length=1, max_length=10, pattern=r"^[0-9]+$", description="Target pipeline id")
    stage_id: str | None = Field(default=None, max_length=50,
                                 description="A stage of the target pipeline (crm_stages kind=deal pipeline=…); "
                                             "default: its first open stage")


@tool("crm.move_pipeline", title="Move a deal to another pipeline", scopes=CRM_RECORDS_WRITE, risk=Risk.WRITE)
async def move_pipeline(ctx: ToolContext, data: MovePipelineIn) -> dict[str, Any]:
    """Move a Sales Academy deal to another pipeline (and stage). The deal journey re-reads it at once.
    When a Sales Academy pipeline is pinned (CRM_DEAL_CATEGORY_ID), moving out of it ends the backend's
    follow-up: the answer says so in `leaves_sales_academy_scope`. Tell the user before doing that."""
    async with crm_db() as session:
        result = await run(sales_academy_crm(session).move_deal_pipeline(data.deal_id, pipeline=data.pipeline,
                                                                         stage_id=data.stage_id))
    if result.get("changed"):
        result["woke"] = await _wake("deal", data.deal_id)
        ctx.record("crm.moved_pipeline", "crm_deal", data.deal_id, result.get("from"),
                   {"pipeline": result["pipeline"], "stage": result["stage_id"]})
    return result


@tool("crm.permissions", title="Bitrix webhook permissions check", scopes=CRM_RECORDS_READ)
async def permissions(ctx: ToolContext, data: NoIn) -> dict[str, Any]:
    """Which scopes each Bitrix REST endpoint (inbound webhook, fallback) holds versus what the backend
    needs (crm, user_brief, task, bizproc), whether it acts as a portal admin (needed for stage and pipeline
    edits), and how many of each outbound-webhook event arrived in the last 7 days."""
    async with crm_db() as session:
        return await run(sales_academy_crm(session).permissions())
