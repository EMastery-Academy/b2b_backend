"""Marketing-side read endpoints for the B2B operations dashboard: contacts, signals, tags, runs.

Same paths in newwebsitebackend (``crm`` module, prod until the cutover) — keep them in step (dashboard ``npm run api:parity``).
"""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlmodel.ext.asyncio.session import AsyncSession

from app.modules.identity import AdminUser, require_permissions
from app.modules.identity.domain.scopes import MARKETING_READ, MARKETING_WRITE
from app.modules.marketing.domain import dashboard as dash
from app.modules.marketing.domain.intent import ALERT_AT, WINDOW
from app.modules.marketing.infrastructure.dashboard_queries import (
    MarketingDashboardQueries,
    since_window,
)
from app.modules.marketing.infrastructure.database import get_marketing_session

router = APIRouter(prefix="/admin/crm/marketing", tags=["Admin CRM dashboard"])

_read = require_permissions(MARKETING_READ, MARKETING_WRITE)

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


def _tags(raw: Any) -> list[str]:
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return []
    return [str(tag) for tag in value] if isinstance(value, list) else []


# ---------------------------------------------------------------------- schemas


class CrmMktSeries(BaseModel):
    key: str
    total: int
    points: list[int]


class CrmMktRunCount(BaseModel):
    automation: str
    status: str
    count: int


class CrmMktStatsOut(BaseModel):
    range: dict[str, str]
    contacts: int
    hot_contacts: int
    hot_threshold: int
    days: list[str]
    signals: list[CrmMktSeries]
    signal_total: int
    points: list[CrmMktSeries]
    runs: list[CrmMktRunCount]


class CrmMktContactOut(BaseModel):
    email: str
    full_name: str | None
    company: str | None
    lead_id: UUID | None
    tags: list[str]
    intent_score: int
    last_signal_at: datetime | None
    last_marketing_email_at: datetime | None
    intent_alerted_at: datetime | None
    created_at: datetime
    updated_at: datetime


class CrmMktContactPage(BaseModel):
    items: list[CrmMktContactOut]
    total: int
    limit: int
    offset: int


class CrmMktTagCount(BaseModel):
    tag: str
    count: int


class CrmMktTagGroup(BaseModel):
    group: str
    tags: list[CrmMktTagCount]
    total: int


class CrmMktTagsOut(BaseModel):
    contacts: int
    groups: list[CrmMktTagGroup]


class CrmMktRunOut(BaseModel):
    workflow_id: str
    automation: str
    lead_id: UUID | None
    status: str
    current_step: str | None
    detail: str | None
    started_at: datetime
    updated_at: datetime
    email: str | None
    company: str | None


class CrmMktRunPage(BaseModel):
    items: list[CrmMktRunOut]
    total: int
    limit: int
    offset: int


# ---------------------------------------------------------------------- routes


@router.get(
    "/stats",
    response_model=CrmMktStatsOut,
    summary="Marketing activity for a KSA day range",
)
async def marketing_stats(
    start: FromDay = None,
    end: ToDay = None,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_marketing_session),
) -> CrmMktStatsOut:
    """Intent signals per day (count and points), automation runs started in the range, and how many
    contacts are hot right now (30-day score at or above the rep-alert threshold)."""
    rng = _range(start, end)
    q = MarketingDashboardQueries(session)
    rows = await q.signals_daily(rng.start, rng.end)
    signals = dash.daily_series(rows, rng)
    points = dash.daily_series(rows, rng, value="points")
    return CrmMktStatsOut(
        range=rng.as_dict(),
        contacts=await q.contact_total(),
        hot_contacts=await q.hot_contacts(
            since=since_window(WINDOW.days), threshold=ALERT_AT
        ),
        hot_threshold=ALERT_AT,
        days=signals["days"],
        signals=signals["series"],
        signal_total=signals["total"],
        points=points["series"],
        runs=[
            CrmMktRunCount(automation=r["automation"], status=r["status"], count=int(r["n"]))
            for r in await q.run_counts(rng)
        ],
    )


@router.get(
    "/contacts",
    response_model=CrmMktContactPage,
    summary="Marketing contacts with their 30-day intent score",
)
async def list_contacts(
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    q: Annotated[
        str | None, Query(max_length=120, description="Email, name or company contains")
    ] = None,
    tag: Annotated[
        str | None,
        Query(max_length=80, description="Exact tag, e.g. seg:hot or stage:sql"),
    ] = None,
    min_score: Annotated[int | None, Query(ge=0, le=1000)] = None,
    sort: Literal["updated", "score"] = "updated",
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_marketing_session),
) -> CrmMktContactPage:
    rows, total = await MarketingDashboardQueries(session).list_contacts(
        limit=limit,
        offset=offset,
        since=since_window(WINDOW.days),
        q=q,
        tag=tag,
        min_score=min_score,
        sort=sort,
    )
    items = [
        CrmMktContactOut(
            email=row["email"],
            full_name=row["full_name"],
            company=row["company"],
            lead_id=row["lead_id"],
            tags=_tags(row["tags_json"]),
            intent_score=int(row["intent_score"] or 0),
            last_signal_at=row["last_signal_at"],
            last_marketing_email_at=row["last_marketing_email_at"],
            intent_alerted_at=row["intent_alerted_at"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
        for row in rows
    ]
    return CrmMktContactPage(items=items, total=total, limit=limit, offset=offset)


@router.get(
    "/tags",
    response_model=CrmMktTagsOut,
    summary="How many contacts carry each tag, by tag group",
)
async def tag_summary(
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_marketing_session),
) -> CrmMktTagsOut:
    """The segments as the automations see them: ``seg:*``, ``stage:*``, ``evt:*``, ``src:*``,
    ``form:*``, ``beh:*`` and ``flag:*`` tags across marketing contacts."""
    q = MarketingDashboardQueries(session)
    return CrmMktTagsOut(
        contacts=await q.contact_total(),
        groups=[CrmMktTagGroup(**group) for group in dash.tag_groups(await q.tag_counts())],
    )


@router.get("/runs/page", response_model=CrmMktRunPage, summary="Automation runs, paged")
async def list_runs(
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    automation: Annotated[str | None, Query(max_length=40)] = None,
    run_status: Annotated[str | None, Query(alias="status", max_length=20)] = None,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_marketing_session),
) -> CrmMktRunPage:
    rows, total = await MarketingDashboardQueries(session).list_runs(
        limit=limit, offset=offset, automation=automation, status=run_status
    )
    return CrmMktRunPage(
        items=[CrmMktRunOut(**row) for row in rows], total=total, limit=limit, offset=offset
    )
