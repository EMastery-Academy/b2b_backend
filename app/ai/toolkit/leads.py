"""Leads (`/admin/crm/leads*`): search with every lead-list filter, facets, one lead with its journey
timeline and tags, segment counts, manual tags, and journey control (live state, wake, stop).

Reads need `sales:read` (or `sales:write`), writes `sales:write`, like the REST routes; each tool calls
the same route function or application service. Adding a manual tag starts the marketing flows that
trigger on it (and mirrors it to ActiveCampaign); removing one is destructive and two-step.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Literal
from uuid import UUID

from pydantic import Field

from app.ai.mcp.prompts import PROMPTS
from app.ai.mcp.resources import EXTRA
from app.ai.toolkit._sales import (
    LEADS_READ,
    LEADS_WRITE,
    crm_db,
    dump,
    run,
    sales_academy_crm_provider,
)
from app.ai.toolkit.base import Input, Risk, ToolContext, tool
from app.core.config import get_settings
from app.core.mcp import Prompt, PromptArgument, Resource

STEP_LIMIT = 40

# --------------------------------------------------------------------------- reference

SEGMENTS: dict[str, str] = {
    "S01": "Hot (buying within a month) and the person booking is a decision maker",
    "S02": "Hot (buying within a month), not a decision maker",
    "S03": "Warm (within 3 months)",
    "S04": "Cold (exploring only)",
    "S05": "Lead plan (100+ employees)",
    "S06": "Growth plan with HR as the contact (or read the Qiwa FAQ)",
    "S07": "Start plan (10–49 employees)",
    "S08": "Built in ActiveCampaign from tags (per-tag audience)",
    "S09": "Built in ActiveCampaign from tags (per-tag audience)",
    "S10": "Invited decision makers (invite:dm contacts, no CRM lead)",
    "S11": "Committee missing: neither the booker nor their named partner decides",
    "S12": "Outside Saudi Arabia",
    "S13": "Personal email address (check the company before the session)",
    "S14": "Not booked yet and back on the pricing page (pricing_return signal)",
    "S15": "Built in ActiveCampaign from tag combinations",
    "S16": "Built in ActiveCampaign from tag combinations",
    "S17": "Built in ActiveCampaign from tag combinations",
}
COMPUTED_SEGMENTS = ("S01", "S02", "S03", "S04", "S05", "S06", "S07", "S11", "S12", "S13")


def _tags_reference() -> str:
    import json

    from app.modules.marketing.domain.segmentation import PLANS, ROLES, TIMELINES
    from app.modules.sales.application.admin_crm import (
        RESERVED_TAG_AREAS,
        RESERVED_TAG_PREFIXES,
    )
    from app.modules.sales.domain.automation_matrix import Tag
    from app.modules.sales.domain.dashboard import FUNNEL_FLAGS, FUNNEL_POSITIONS

    return json.dumps({
        "journey_milestones": {
            "tags": [tag.value for tag in Tag],
            "note": "SA-* tags are set by the journeys only. The lead list's `funnel` filter reads them.",
            "funnel_positions": {key: {"has": list(has), "not": list(not_)}
                                 for key, (has, not_) in FUNNEL_POSITIONS.items()},
            "flags": FUNNEL_FLAGS,
        },
        "booking_answer_tags": {
            "note": "Derived from the booking answers (filter with `segment_tag`); never stored by hand.",
            "time": [value[2] for value in TIMELINES.values()],
            "plan": [value[1] for value in PLANS.values()],
            "role": [value[1] for value in ROLES.values()],
            "other_families": ["sector:<code>", "pain:<category>", "src:<channel>", "geo:sa|gcc|other",
                               "stage:lead|mql|sql|opportunity|customer", "committee:missing_dm|invited_dm",
                               "email:personal"],
        },
        "manual_tags": {
            "shape": "area:value in lowercase letters, digits, _ . - (e.g. campaign:ramadan, interest:ai)",
            "reserved_areas": list(RESERVED_TAG_AREAS),
            "reserved_prefixes": list(RESERVED_TAG_PREFIXES),
            "effect": "leads_tag_add starts every published flow whose trigger is tag_added with this tag, and "
                      "adds the tag to the ActiveCampaign contact.",
        },
    }, ensure_ascii=False, indent=2)


def _segments_reference() -> str:
    import json

    return json.dumps({
        "segments": SEGMENTS,
        "computed_by_backend": list(COMPUTED_SEGMENTS),
        "note": "Computed segments come from the booking answers (filter leads with `segment`). The others "
                "are ActiveCampaign tag combinations; count them with leads_segments or in ActiveCampaign.",
    }, ensure_ascii=False, indent=2)


EXTRA.extend([
    Resource("b2b://reference/tags", "tags", "Tag families: journey milestones, booking-answer tags, manual tags.",
             "application/json", _tags_reference, scopes=LEADS_READ, title="Tags"),
    Resource("b2b://reference/segments", "segments", "Lead segments S01–S17 and which ones the backend computes.",
             "application/json", _segments_reference, scopes=LEADS_READ, title="Segments"),
])

PROMPTS.append(Prompt(
    name="investigate-lead",
    title="Investigate a lead end to end",
    description="Trace one lead across the journey, tags, CRM records and marketing.",
    arguments=(PromptArgument("lead", "Lead id (UUID), email, phone, company or Bitrix lead/deal id", True),),
    template=(
        "Investigate the Sales Academy lead {lead} using the B2B MCP.\n"
        "1. leads_search with q={lead} and open the match with leads_get (journey executions, step "
        "timeline, tags).\n"
        "2. Read b2b://reference/tags and b2b://reference/segments to explain its funnel position and segments.\n"
        "3. If it has a Bitrix lead or deal id, crm_get it (stage, rep, amount) and crm_deals_for_lead.\n"
        "4. List failed or skipped steps with their error and say what blocked the journey.\n"
        "5. Recommend the next action (wake the journey, a note or task for the rep, a manual tag). Do not "
        "write anything until the user agrees."
    ),
    scopes=LEADS_READ,
))


# --------------------------------------------------------------------------- inputs


class SearchIn(Input):
    q: str | None = Field(default=None, max_length=120, description="Company, name, email or phone contains; or a Bitrix lead/deal id")
    funnel: Literal["won", "quoted", "attended", "no_show", "booked", "registered", "nurture", "unsubscribed"] | None = None
    segment: str | None = Field(default=None, pattern=r"^S[0-9]{2}$", description="S01–S17 (booking-answer segment)")
    segment_tag: str | None = Field(default=None, max_length=60, description="time:month, plan:start, sector:retail …")
    tag: str | None = Field(default=None, max_length=91, description="Has this tag (SA-* milestone or a manual tag)")
    stage: str | None = Field(default=None, max_length=40)
    status: str | None = Field(default=None, max_length=20, description="Journey status (running, pending_start, done …)")
    bitrix_status: str | None = Field(default=None, max_length=50,
                                      description="Exact CRM lead status id (read crm_stages), e.g. the No Answer 2 status")
    source: str | None = Field(default=None, max_length=40)
    utm_source: str | None = Field(default=None, max_length=200)
    country_code: str | None = Field(default=None, min_length=2, max_length=2)
    assigned_user_id: int | None = None
    created_from: date | None = Field(default=None, description="First KSA day (inclusive)")
    created_to: date | None = Field(default=None, description="Last KSA day (inclusive)")
    limit: int = Field(default=20, ge=1, le=200)
    offset: int = Field(default=0, ge=0)


class NoIn(Input):
    pass


class LeadIn(Input):
    lead_id: UUID


class TagIn(Input):
    lead_id: UUID
    tag: str = Field(min_length=3, max_length=91, description="`area:value`, e.g. campaign:ramadan")


class JourneyStopIn(LeadIn):
    workflow_ids: list[str] | None = Field(default=None, description="Default: every running automation of the lead")
    dry_run: bool = True
    confirm_token: str | None = None


class TagRemoveIn(TagIn):
    dry_run: bool = True
    confirm_token: str | None = None


# --------------------------------------------------------------------------- tools


@tool("leads.search", title="Search leads", scopes=LEADS_READ)
async def search(ctx: ToolContext, data: SearchIn) -> dict[str, Any]:
    """Sales Academy leads, newest first, with every filter of the dashboard's lead list (funnel position,
    S01–S17 segment, booking-answer tag, SA-* or manual tag, stage, status, source, UTM, country, rep,
    KSA day range). Returns a page with `total`, read live from the database. Leads deleted in Bitrix are
    left out (status=deleted lists them); after the user deletes or edits records in Bitrix, call
    `leads_sync_from_crm` first, then search again, never reuse an earlier count."""
    from app.modules.sales.presentation.admin_router import list_leads

    async with crm_db() as session:
        page = await run(list_leads(
            limit=data.limit, offset=data.offset, stage=data.stage, q=data.q, source=data.source,
            lead_status=data.status, bitrix_status=data.bitrix_status, utm_source=data.utm_source, country_code=data.country_code,
            assigned_user_id=data.assigned_user_id, tag=data.tag, funnel=data.funnel, segment=data.segment,
            segment_tag=data.segment_tag, created_from=data.created_from, created_to=data.created_to,
            _=ctx.user, session=session))
    return dump(page)


@tool("leads.facets", title="Lead counts by funnel, segment and tag", scopes=LEADS_READ)
async def facets(ctx: ToolContext, data: NoIn) -> dict[str, Any]:
    """Counts behind the lead list's quick filters: funnel position, nurture/unsubscribed flags, segments
    S01–S17, booking-answer tags, journey status and stage (newest 5000 leads)."""
    from app.modules.sales.presentation.admin_router import lead_facets_view

    async with crm_db() as session:
        return await run(lead_facets_view(_=ctx.user, session=session))


@tool("leads.segments", title="Segments with lead counts", scopes=LEADS_READ)
async def segments(ctx: ToolContext, data: NoIn) -> dict[str, Any]:
    """Every segment S01–S17 with its meaning and the number of leads in it (computed segments only; the
    others are ActiveCampaign tag combinations)."""
    counts = await facets(ctx, data)
    by_code = counts.get("segments", {})
    return {
        "counted_leads": counts.get("counted"),
        "segments": [
            {"code": code, "meaning": meaning, "computed": code in COMPUTED_SEGMENTS,
             "leads": by_code.get(code, 0) if code in COMPUTED_SEGMENTS else None}
            for code, meaning in SEGMENTS.items()
        ],
    }


@tool("leads.get", title="Open a lead", scopes=LEADS_READ)
async def get(ctx: ToolContext, data: LeadIn) -> dict[str, Any]:
    """One lead with its journeys (executions), the newest steps of its timeline (what was sent, skipped
    or failed, and why) and its tags (SA-* milestones and manual tags)."""
    from app.modules.sales.infrastructure.repositories import CrmRepository
    from app.modules.sales.presentation.admin_router import get_lead

    async with crm_db() as session:
        detail = dump(await run(get_lead(lead_id=data.lead_id, _=ctx.user, session=session)))
        tags = await CrmRepository(session).tags_for(f"lead:{data.lead_id}")
    steps = detail.get("steps", [])
    return {
        "lead": detail["lead"],
        "tags": tags,
        "executions": detail.get("executions", []),
        "steps": steps[-STEP_LIMIT:],
        "steps_total": len(steps),
    }


@tool("leads.tag_add", title="Tag a lead", scopes=LEADS_WRITE, risk=Risk.WRITE)
async def tag_add(ctx: ToolContext, data: TagIn) -> dict[str, Any]:
    """Add a manual `area:value` tag to a lead (e.g. campaign:ramadan). Starts every published flow
    triggered by this tag and mirrors the tag to ActiveCampaign. System tags (SA-*, booking-answer,
    event and form families) are refused: read b2b://reference/tags. Idempotent."""
    from app.modules.sales.application.admin_crm import LeadTagService
    from app.modules.sales.infrastructure.repositories import CrmRepository

    async with crm_db() as session:
        result = await run(LeadTagService(CrmRepository(session), get_settings()).add(data.lead_id, data.tag))
    if result["created"]:
        ctx.record("lead.tag_added", "lead", data.lead_id, None, {"tag": result["tag"], "ref": result["tag"]})
    return result


@tool("leads.tag_remove", title="Remove a manual tag from a lead", scopes=LEADS_WRITE, risk=Risk.DESTRUCTIVE)
async def tag_remove(ctx: ToolContext, data: TagRemoveIn) -> dict[str, Any]:
    """Remove a manual tag from a lead. Two steps: dry_run=true shows what changes and returns a
    confirm_token; call again with dry_run=false and the token. The marketing contact and ActiveCampaign
    keep the tag (flows already started keep running)."""
    from app.modules.sales.application.admin_crm import LeadTagService, check_manual_tag
    from app.modules.sales.infrastructure.repositories import CrmRepository

    tag = await run(_checked(check_manual_tag, data.tag))
    target = f"lead:{data.lead_id}:{tag}"
    async with crm_db() as session:
        service = LeadTagService(CrmRepository(session), get_settings())
        tags = await run(service.tags(data.lead_id))
        if tag not in tags:
            raise_not_found(f"The lead has no {tag} tag")
        if data.dry_run:
            return {"dry_run": True, "lead_id": str(data.lead_id), "tag": tag, "tags_now": tags,
                    "effect": "The tag leaves the lead (list filters, audiences). Marketing and ActiveCampaign "
                              "keep it.", "confirm_token": ctx.confirm_token(target)}
        ctx.check_confirm(data.confirm_token, target)
        result = await run(service.remove(data.lead_id, tag))
    ctx.record("lead.tag_removed", "lead", data.lead_id, {"tag": tag}, None)
    return result


@tool("leads.wake", title="Wake a lead's journey", scopes=LEADS_WRITE, risk=Risk.WRITE)
async def wake(ctx: ToolContext, data: LeadIn) -> dict[str, Any]:
    """Start the lead's journey if it never started, or make it re-read the CRM now (after a rep changed
    the stage). Safe to repeat."""
    from app.modules.sales.presentation.admin_router import wake_lead

    async with crm_db() as session:
        result = await run(wake_lead(lead_id=data.lead_id, _=ctx.user, session=session, settings=get_settings()))
    ctx.record("lead.journey_woken", "lead", data.lead_id, None, result)
    return result


@tool("leads.sync_from_crm", title="Re-read all leads from the CRM now", scopes=LEADS_WRITE, risk=Risk.WRITE)
async def sync_from_crm(ctx: ToolContext, data: NoIn) -> dict[str, Any]:
    """Re-read every open Sales Academy lead from Bitrix now and copy what changed there: a lead deleted in
    Bitrix leaves every list and count (status `deleted`) and its automations stop; an edited name, email,
    phone, company, status or rep is copied. The backend also does this on its own every hour and on every
    Bitrix webhook. Call it before counting leads when the user says they just deleted or edited records in
    Bitrix. Returns how many were checked, deleted and updated, with the deleted leads listed."""
    from app.modules.sales.application.services import sweep_leads
    from app.modules.sales.infrastructure.repositories import CrmRepository
    from app.modules.sales.infrastructure.temporal import LazyCrmStarter

    async with crm_db() as session:
        result = await run(sweep_leads(CrmRepository(session), sales_academy_crm_provider(), LazyCrmStarter(get_settings())))
    if result["deleted"] or result["updated"]:
        ctx.record("lead.crm_synced", "lead", "all", None,
                   {k: result[k] for k in ("checked", "deleted", "updated", "errors")})
    return result


def _journeys():  # noqa: ANN202
    from app.modules.sales.application.journey_control import JourneyControl
    from app.modules.sales.infrastructure.repositories import CrmRepository
    from app.modules.sales.infrastructure.temporal import LazyCrmStarter

    return lambda session: JourneyControl(CrmRepository(session), LazyCrmStarter(get_settings()))


@tool("leads.journey", title="A lead's automations, live", scopes=LEADS_READ)
async def journey(ctx: ToolContext, data: LeadIn) -> dict[str, Any]:
    """Every automation of a lead (lead journey, hesitant-customer sequences, nurture series, deal journey) with
    its live status and state: current CRM status and stage, the step it waits for and when, the no-answer
    ladder position, what was sent. Use it to explain what will happen next to a lead."""
    async with crm_db() as session:
        return await run(_journeys()(session).state(data.lead_id))


@tool("leads.journey_stop", title="Stop a lead's automations", scopes=LEADS_WRITE, risk=Risk.DESTRUCTIVE)
async def journey_stop(ctx: ToolContext, data: JourneyStopIn) -> dict[str, Any]:
    """Stop a lead's running automations (all, or the given workflow ids): no more emails, WhatsApp, tasks or
    automatic moves. The CRM record is not changed. Two steps: dry_run=true lists what would stop and returns a
    confirm_token; call again with dry_run=false and the token. `leads_wake` (or a rep's next CRM change)
    starts the lead journey again; steps already done are never repeated."""
    async with crm_db() as session:
        control = _journeys()(session)
        running = await run(control.running(data.lead_id))
        targets = running if data.workflow_ids is None else [wid for wid in data.workflow_ids if wid in running]
        target = f"journey-stop:{data.lead_id}:{','.join(sorted(targets))}"
        if data.dry_run:
            return {"dry_run": True, "lead_id": str(data.lead_id), "would_stop": targets, "running": running,
                    "confirm_token": ctx.confirm_token(target)}
        ctx.check_confirm(data.confirm_token, target)
        result = await run(control.stop(data.lead_id, targets))
    ctx.record("lead.journey_stopped", "lead", data.lead_id, {"running": running}, result)
    return result


async def _checked(fn: Any, value: Any) -> Any:
    return fn(value)


def raise_not_found(message: str) -> None:
    from app.ai.toolkit.base import ToolError

    raise ToolError("not_found", message)
