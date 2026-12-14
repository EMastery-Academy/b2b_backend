"""Pipeline (`/admin/crm/stats/*`, `/deals`, `/steps`, `/stages`, `/reconcile`): funnel and KPI stats for a
KSA day range, deal journeys, the step feed, the CRM stage map, and a reconcile run.

Reads need `sales:read` (or `sales:write`); reconcile needs `sales:write`. Each tool calls the same
route function as the dashboard, so numbers match it exactly.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import Field

from app.ai.mcp.prompts import PROMPTS
from app.ai.toolkit._sales import LEADS_READ, LEADS_WRITE, crm_db, dump, run
from app.ai.toolkit.base import Input, Risk, ToolContext, tool
from app.core.config import get_settings
from app.core.mcp import Prompt, PromptArgument

PROMPTS.append(Prompt(
    name="weekly-pipeline-review",
    title="Weekly pipeline review",
    description="KPIs, funnel, stuck journeys and failed messages for the last week, with actions.",
    arguments=(PromptArgument("days", "How many KSA days to review (default 7)"),),
    defaults={"days": "7"},
    template=(
        "Review the Sales Academy pipeline for the last {days} KSA days using the B2B MCP.\n"
        "1. pipeline_overview and pipeline_funnel for the range (compare with the previous period).\n"
        "2. pipeline_leads grouped by source and by utm_source: which channels brought leads, which converted.\n"
        "3. pipeline_messages: email and WhatsApp sent vs failed; pipeline_steps status=failed for the reasons.\n"
        "4. leads_search funnel=booked and funnel=no_show: who needs a rep follow-up.\n"
        "5. Summarise in a short table, then list concrete actions (wake journeys, notes or tasks for reps, "
        "manual tags for a campaign). Ask before writing anything."
    ),
    scopes=LEADS_READ,
))


class RangeIn(Input):
    start: date | None = Field(default=None, description="First KSA day (default: 30 days before `end`)")
    end: date | None = Field(default=None, description="Last KSA day (default: today in KSA)")


class LeadsSeriesIn(RangeIn):
    group_by: Literal["source", "utm_source", "country", "stage", "status"] = "source"


class NoIn(Input):
    pass


class DealsIn(Input):
    stage: str | None = Field(default=None, max_length=40)
    status: str | None = Field(default=None, max_length=20)
    limit: int = Field(default=20, ge=1, le=200)
    offset: int = Field(default=0, ge=0)


class StepsIn(Input):
    status: str | None = Field(default=None, max_length=20, description="succeeded, failed, skipped, pending …")
    action: str | None = Field(default=None, max_length=40, description="email, whatsapp, tag, task …")
    kind: Literal["lead", "deal", "marketing", "sequence", "nurture", "campaign"] | None = None
    since: datetime | None = None
    limit: int = Field(default=30, ge=1, le=200)
    offset: int = Field(default=0, ge=0)


@tool("pipeline.overview", title="Pipeline KPIs", scopes=LEADS_READ)
async def overview(ctx: ToolContext, data: RangeIn) -> dict[str, Any]:
    """Leads, booked, attended, quotes and won in the range vs the previous period of the same length,
    lead-to-won rate, top sources and countries, journeys running now and messages sent."""
    from app.modules.sales.presentation.dashboard_router import stats_overview

    async with crm_db() as session:
        return dump(await run(stats_overview(start=data.start, end=data.end, _=ctx.user, session=session)))


@tool("pipeline.funnel", title="Milestone funnel", scopes=LEADS_READ)
async def funnel(ctx: ToolContext, data: RangeIn) -> dict[str, Any]:
    """SA-* milestone funnel (registered → booked → attended → quote → won) for the range, with step rates."""
    from app.modules.sales.presentation.dashboard_router import stats_funnel

    async with crm_db() as session:
        return dump(await run(stats_funnel(start=data.start, end=data.end, _=ctx.user, session=session)))


@tool("pipeline.leads", title="New leads per day", scopes=LEADS_READ)
async def leads_series(ctx: ToolContext, data: LeadsSeriesIn) -> dict[str, Any]:
    """New leads per KSA day, split by source, utm_source, country, stage or status."""
    from app.modules.sales.presentation.dashboard_router import stats_leads

    async with crm_db() as session:
        return dump(await run(stats_leads(start=data.start, end=data.end, group_by=data.group_by, _=ctx.user,
                                          session=session)))


@tool("pipeline.messages", title="Emails and WhatsApp per day", scopes=LEADS_READ)
async def messages(ctx: ToolContext, data: RangeIn) -> dict[str, Any]:
    """Customer emails and WhatsApp messages per KSA day by outcome (succeeded, failed, skipped), with totals."""
    from app.modules.sales.presentation.dashboard_router import stats_messages

    async with crm_db() as session:
        return dump(await run(stats_messages(start=data.start, end=data.end, _=ctx.user, session=session)))


@tool("pipeline.stages", title="Leads per stage and the CRM stage map", scopes=LEADS_READ)
async def stages(ctx: ToolContext, data: NoIn) -> dict[str, Any]:
    """Leads per journey stage (all time) and the CRM stage map (each Bitrix status/stage and the meaning
    the journeys give it)."""
    from app.modules.sales.presentation.admin_router import list_stages
    from app.modules.sales.presentation.dashboard_router import stats_stages

    async with crm_db() as session:
        counts = dump(await run(stats_stages(_=ctx.user, session=session)))
        stage_map = dump(await run(list_stages(_=ctx.user, session=session)))
    return {"leads_by_stage": counts, "stage_map": stage_map}


@tool("pipeline.deals", title="Deal journeys", scopes=LEADS_READ)
async def deals(ctx: ToolContext, data: DealsIn) -> dict[str, Any]:
    """Deals the deal journeys follow, each with the lead converted into it (filter by stage or status)."""
    from app.modules.sales.presentation.dashboard_router import list_deals

    async with crm_db() as session:
        return dump(await run(list_deals(limit=data.limit, offset=data.offset, stage=data.stage,
                                         deal_status=data.status, _=ctx.user, session=session)))


@tool("pipeline.steps", title="Step feed", scopes=LEADS_READ)
async def steps(ctx: ToolContext, data: StepsIn) -> dict[str, Any]:
    """The newest journey and marketing steps (emails, WhatsApp, tags, tasks) with status and error; filter
    by status, action, workflow kind or time."""
    from app.modules.sales.presentation.dashboard_router import list_steps

    async with crm_db() as session:
        return dump(await run(list_steps(limit=data.limit, offset=data.offset, step_status=data.status,
                                         action=data.action, kind=data.kind, since=data.since, _=ctx.user,
                                         session=session)))


@tool("pipeline.reconcile", title="Reconcile with the CRM now", scopes=LEADS_WRITE, risk=Risk.WRITE)
async def reconcile(ctx: ToolContext, data: NoIn) -> dict[str, Any]:
    """Re-read recent CRM changes and start or wake the journeys that missed a webhook (the worker also
    runs this on a schedule). Returns what it found and woke."""
    from app.modules.sales.presentation.admin_router import reconcile_now

    async with crm_db() as session:
        result = await run(reconcile_now(_=ctx.user, session=session, settings=get_settings()))
    ctx.record("crm.reconciled", "crm", "reconcile", None, dict(result))
    return result
