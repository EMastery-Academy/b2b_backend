"""Sales-side read endpoints for the B2B operations dashboard: stats, deals, step feed, webhooks.

Same paths in newwebsitebackend (``crm`` module, prod until the cutover) — keep them in step (dashboard ``npm run api:parity``).
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlmodel.ext.asyncio.session import AsyncSession

from app.modules.identity import AdminUser, require_permissions
from app.modules.identity.domain.scopes import SALES_READ, SALES_WRITE
from app.modules.sales.domain import dashboard as dash
from app.modules.sales.infrastructure.dashboard_queries import SalesDashboardQueries
from app.modules.sales.infrastructure.database import get_crm_session

router = APIRouter(prefix="/admin/crm", tags=["Admin CRM dashboard"])

_read = require_permissions(SALES_READ, SALES_WRITE)

FromDay = Annotated[
    date | None,
    Query(
        alias="from",
        description="First KSA day (inclusive). Default: 30 days before `to`.",
    ),
]
ToDay = Annotated[
    date | None,
    Query(alias="to", description="Last KSA day (inclusive). Default: today in KSA."),
]


def _range(start: date | None, end: date | None) -> dash.DayRange:
    try:
        return dash.day_range(start, end)
    except dash.RangeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# ---------------------------------------------------------------------- schemas


class CrmDashKpi(BaseModel):
    value: int
    previous: int
    delta: float | None


class CrmDashBreakdownRow(BaseModel):
    key: str
    count: int


class CrmDashOverviewOut(BaseModel):
    range: dict[str, str]
    leads: CrmDashKpi
    booked: CrmDashKpi
    attended: CrmDashKpi
    quotes: CrmDashKpi
    won: CrmDashKpi
    lead_to_won: float | None
    by_source: list[CrmDashBreakdownRow]
    by_country: list[CrmDashBreakdownRow]
    journeys: dict[str, int]
    messages: dict[str, dict[str, int]]


class CrmDashFunnelStep(BaseModel):
    tag: str
    count: int
    from_previous: float | None
    from_top: float | None


class CrmDashFunnelExit(BaseModel):
    tag: str
    count: int


class CrmDashFunnelOut(BaseModel):
    range: dict[str, str]
    steps: list[CrmDashFunnelStep]
    exits: list[CrmDashFunnelExit]


class CrmDashSeries(BaseModel):
    key: str
    total: int
    points: list[int]


class CrmDashSeriesOut(BaseModel):
    range: dict[str, str]
    days: list[str]
    series: list[CrmDashSeries]
    total: int


class CrmDashMessagesOut(CrmDashSeriesOut):
    totals: dict[str, dict[str, int]]


class CrmDashStageCount(BaseModel):
    stage: str
    count: int


class CrmDashDealOut(BaseModel):
    workflow_id: str
    bitrix_deal_id: int | None
    stage: str | None
    bitrix_stage_id: str | None
    status: str
    current_step: str | None
    next_run_at: datetime | None
    started_at: datetime
    updated_at: datetime
    lead_id: UUID | None
    company: str | None
    full_name: str | None
    email: str | None
    phone: str | None
    assigned_user_id: int | None
    sales_employees: int | None


class CrmDashDealPage(BaseModel):
    items: list[CrmDashDealOut]
    total: int
    limit: int
    offset: int


class CrmDashStepFeedOut(BaseModel):
    workflow_id: str
    workflow_kind: str
    step_key: str
    action: str
    status: str
    attempts: int
    provider_reference: str | None
    detail: str | None
    error: str | None
    created_at: datetime
    executed_at: datetime | None
    lead_id: UUID | None
    bitrix_entity_id: int | None
    company: str | None
    full_name: str | None


class CrmDashStepPage(BaseModel):
    items: list[CrmDashStepFeedOut]
    total: int
    limit: int
    offset: int


class CrmDashInboundEventOut(BaseModel):
    event_id: UUID
    source: str
    event_type: str
    entity_type: str
    entity_id: int
    status: str
    attempts: int
    error: str | None
    received_at: datetime
    processed_at: datetime | None


class CrmDashInboundHealth(BaseModel):
    source: str
    status: str
    count: int
    last_received_at: datetime | None


class CrmDashInboundPage(BaseModel):
    items: list[CrmDashInboundEventOut]
    total: int
    limit: int
    offset: int
    last_24h: list[CrmDashInboundHealth]


# ---------------------------------------------------------------------- stats


def _kpi(current: int, previous: int) -> CrmDashKpi:
    return CrmDashKpi(value=current, previous=previous, delta=dash.delta(current, previous))


@router.get(
    "/stats/overview",
    response_model=CrmDashOverviewOut,
    summary="Dashboard KPIs for a KSA day range",
)
async def stats_overview(
    start: FromDay = None,
    end: ToDay = None,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
) -> CrmDashOverviewOut:
    """Leads and SA-* milestones in the range vs the same number of days before it, top sources and
    countries, journeys running now, failed steps in the last 24 h and messages sent in the range."""
    rng = _range(start, end)
    prev = rng.previous()
    q = SalesDashboardQueries(session)
    leads, leads_prev = await q.lead_count(rng), await q.lead_count(prev)
    tags, tags_prev = await q.tag_counts(rng), await q.tag_counts(prev)
    messages = dash.message_totals(_collapse(await q.messages_daily(rng)))

    def milestone(tag: str) -> CrmDashKpi:
        return _kpi(tags.get(tag, 0), tags_prev.get(tag, 0))

    won = tags.get("SA-Won", 0)
    return CrmDashOverviewOut(
        range=rng.as_dict(),
        leads=_kpi(leads, leads_prev),
        booked=milestone("SA-Booked"),
        attended=milestone("SA-Attended"),
        quotes=milestone("SA-Quote"),
        won=milestone("SA-Won"),
        lead_to_won=round(won / leads, 4) if leads else None,
        by_source=[
            CrmDashBreakdownRow(key=str(r["key"]), count=int(r["n"]))
            for r in await q.lead_breakdown(rng, "source")
        ],
        by_country=[
            CrmDashBreakdownRow(key=str(r["key"]), count=int(r["n"]))
            for r in await q.lead_breakdown(rng, "country")
        ],
        journeys=await q.journey_counts(),
        messages=messages,
    )


def _collapse(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Daily ``[{day, action, status, n}]`` → totals per ``(action, status)``."""
    totals: dict[tuple[str, str], int] = {}
    for row in rows:
        key = (row["action"], row["status"])
        totals[key] = totals.get(key, 0) + int(row["n"])
    return [{"action": a, "status": s, "n": n} for (a, s), n in totals.items()]


@router.get(
    "/stats/funnel",
    response_model=CrmDashFunnelOut,
    summary="SA-* milestone funnel for a KSA day range",
)
async def stats_funnel(
    start: FromDay = None,
    end: ToDay = None,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
) -> CrmDashFunnelOut:
    rng = _range(start, end)
    shaped = dash.funnel(await SalesDashboardQueries(session).tag_counts(rng))
    return CrmDashFunnelOut(range=rng.as_dict(), **shaped)


@router.get(
    "/stats/leads",
    response_model=CrmDashSeriesOut,
    summary="New leads per KSA day, split by a dimension",
)
async def stats_leads(
    start: FromDay = None,
    end: ToDay = None,
    group_by: Literal["source", "utm_source", "country", "stage", "status"] = "source",
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
) -> CrmDashSeriesOut:
    rng = _range(start, end)
    shaped = dash.daily_series(
        await SalesDashboardQueries(session).leads_daily(rng, group_by), rng
    )
    return CrmDashSeriesOut(range=rng.as_dict(), **shaped)


@router.get(
    "/stats/messages",
    response_model=CrmDashMessagesOut,
    summary="Customer emails and WhatsApp per KSA day",
)
async def stats_messages(
    start: FromDay = None,
    end: ToDay = None,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
) -> CrmDashMessagesOut:
    """Journey and marketing steps whose action is ``email`` or ``whatsapp``; one series per
    ``action:status`` (e.g. ``email:succeeded``, ``whatsapp:failed``)."""
    rng = _range(start, end)
    rows = await SalesDashboardQueries(session).messages_daily(rng)
    keyed = [
        {"day": r["day"], "key": f"{r['action']}:{r['status']}", "n": r["n"]}
        for r in rows
    ]
    shaped = dash.daily_series(
        keyed, rng, max_series=len(dash.MESSAGE_ACTIONS) * len(dash.STEP_STATUSES)
    )
    return CrmDashMessagesOut(
        range=rng.as_dict(), totals=dash.message_totals(_collapse(rows)), **shaped
    )


@router.get(
    "/stats/stages",
    response_model=list[CrmDashStageCount],
    summary="Leads per journey stage (all time)",
)
async def stats_stages(
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
) -> list[CrmDashStageCount]:
    rows = await SalesDashboardQueries(session).leads_by_stage()
    return [CrmDashStageCount(stage=str(r["stage"]), count=int(r["n"])) for r in rows]


# ---------------------------------------------------------------------- lists


@router.get("/deals", response_model=CrmDashDealPage, summary="Deal journeys with their lead")
async def list_deals(
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    stage: Annotated[str | None, Query(max_length=40)] = None,
    deal_status: Annotated[str | None, Query(alias="status", max_length=20)] = None,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
) -> CrmDashDealPage:
    """Deals live in the CRM; this lists the ones our deal journeys follow (``workflow_executions``
    with ``kind = deal``), each with the newest lead converted into it."""
    rows, total = await SalesDashboardQueries(session).list_deals(
        limit=limit, offset=offset, stage=stage, status=deal_status
    )
    return CrmDashDealPage(
        items=[CrmDashDealOut(**row) for row in rows], total=total, limit=limit, offset=offset
    )


@router.get(
    "/steps", response_model=CrmDashStepPage, summary="Feed of journey and marketing steps"
)
async def list_steps(
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    step_status: Annotated[str | None, Query(alias="status", max_length=20)] = None,
    action: Annotated[str | None, Query(max_length=40)] = None,
    kind: Literal["lead", "deal", "marketing", "sequence", "journey", "nurture", "campaign"]
    | None = None,
    since: datetime | None = None,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
) -> CrmDashStepPage:
    prefix = {
        "lead": "crm-lead-",
        "deal": "crm-deal-",
        "marketing": "crm-mkt-",
        "sequence": "crm-seq-",
        "journey": "crm-journey-",
        "nurture": "crm-nurture-",
        "campaign": "crm-webinar-",
    }.get(kind or "")
    rows, total = await SalesDashboardQueries(session).list_steps(
        limit=limit,
        offset=offset,
        status=step_status,
        action=action,
        workflow_prefix=prefix,
        since=since,
    )
    items = [
        CrmDashStepFeedOut(workflow_kind=dash.workflow_kind(row["workflow_id"]), **row)
        for row in rows
    ]
    return CrmDashStepPage(items=items, total=total, limit=limit, offset=offset)


@router.get(
    "/inbound-events",
    response_model=CrmDashInboundPage,
    summary="Webhooks received from the CRM, AC and forms",
)
async def list_inbound_events(
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    source: Annotated[str | None, Query(max_length=40)] = None,
    event_status: Annotated[str | None, Query(alias="status", max_length=20)] = None,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
) -> CrmDashInboundPage:
    q = SalesDashboardQueries(session)
    rows, total = await q.list_inbound_events(
        limit=limit, offset=offset, source=source, status=event_status
    )
    health = [
        CrmDashInboundHealth(
            source=r["source"],
            status=r["status"],
            count=int(r["n"]),
            last_received_at=r["last_received_at"],
        )
        for r in await q.inbound_health()
    ]
    return CrmDashInboundPage(
        items=[CrmDashInboundEventOut(**row) for row in rows],
        total=total,
        limit=limit,
        offset=offset,
        last_24h=health,
    )
