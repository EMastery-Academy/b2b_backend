"""Visual automation builder for the B2B operations dashboard: custom marketing flows.

Drafts are edited with an optimistic revision (409 on a stale save). Publishing validates the graph
(one trigger, every step reachable, no loops, every email has published copy, required fields) and
freezes it as a new version; new runs use it, runs in progress keep their pinned copy. Pausing or
archiving a flow stops its runs at their next step. Simulate is a dry run with no side effects.

Same paths and payloads as the B2C backend (``crm``) — keep them in step (dashboard
``npm run api:parity``). Studio documents come from messaging; rep task titles and WhatsApp
templates are registered by sales at the composition root (marketing never imports sales).
"""

from __future__ import annotations

import json
import logging
import secrets
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, Field
from sqlmodel.ext.asyncio.session import AsyncSession

from app.modules.identity import AdminUser, require_permissions
from app.modules.identity.domain.scopes import MARKETING_READ, MARKETING_WRITE
from app.modules.marketing.application import flow_builder
from app.modules.marketing.application.flows import sales_rep_tasks, sales_whatsapp_templates
from app.modules.marketing.domain import flows
from app.modules.marketing.domain.automations import AUTOMATIONS
from app.modules.marketing.infrastructure.database import get_marketing_session
from app.modules.marketing.infrastructure.flow_repository import FlowConflict, FlowRepository
from app.modules.marketing.infrastructure.repositories import MarketingRepository

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/crm/flows", tags=["Admin CRM flows"])

_read = require_permissions(MARKETING_READ, MARKETING_WRITE)
_write = require_permissions(MARKETING_WRITE)

FlowId = Annotated[str, Path(pattern=r"^[a-z0-9]{10,16}$")]
MAX_GRAPH_BYTES = 256 * 1024


# --------------------------------------------------------------------------- schemas


class FlowSummary(BaseModel):
    flow_id: str
    name: str
    description: str | None = None
    status: str
    draft_revision: int
    published_version: int | None = None
    published_at: datetime | None = None
    published_by: str | None = None
    daily_cap: int
    source_builtin: str | None = None
    updated_by: str | None = None
    updated_at: datetime | None = None
    created_at: datetime | None = None
    runs_total: int = 0
    runs_active: int = 0


class FlowOut(FlowSummary):
    draft: dict[str, Any]
    published: dict[str, Any] | None = None
    has_changes: bool = False
    issues: list[dict[str, Any]]


class FlowCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    from_builtin: str | None = Field(default=None, max_length=40)
    from_flow: str | None = Field(default=None, pattern=r"^[a-z0-9]{10,16}$")


class FlowCreated(BaseModel):
    flow_id: str


class DraftIn(BaseModel):
    graph: dict[str, Any]
    base_revision: int = Field(ge=1)
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    daily_cap: int | None = Field(default=None, ge=1, le=100000)


class DraftOut(BaseModel):
    draft_revision: int
    issues: list[dict[str, Any]]


class PublishIn(BaseModel):
    base_revision: int = Field(ge=1)
    note: str | None = Field(default=None, max_length=300)


class PublishOut(BaseModel):
    published_version: int


class StatusIn(BaseModel):
    status: Literal["published", "paused", "archived"]


class StatusOut(BaseModel):
    status: str


class VersionOut(BaseModel):
    flow_id: str
    version: int
    published_by: str | None = None
    published_at: datetime | None = None
    note: str | None = None


class RestoreIn(BaseModel):
    base_revision: int = Field(ge=1)


class SimulateEvent(BaseModel):
    on: Literal["event", "tag_added", "signal"]
    value: str = Field(min_length=1, max_length=80)
    after_hours: float = Field(ge=0, le=24 * 400)


class SimulateIn(BaseModel):
    graph: dict[str, Any] | None = None  # default: the saved draft
    tags: list[str] = Field(default_factory=list, max_length=50)
    intent: int = Field(default=0, ge=0, le=1000)
    is_lead: bool = True
    events: list[SimulateEvent] = Field(default_factory=list, max_length=20)


class SimulateOut(BaseModel):
    ok: bool
    ended: str
    hours: float | None = None
    steps: list[dict[str, Any]]
    issues: list[dict[str, Any]]


class BuiltinOut(BaseModel):
    key: str
    title: str
    then: str | None = None
    graph: dict[str, Any]


class EmailChoice(BaseModel):
    key: str
    source: Literal["studio", "copy"]
    subject: str | None = None


class TriggerIn(BaseModel):
    kind: Literal["tag", "segment"]
    value: str = Field(min_length=2, max_length=92, description="group:value tag, or a segment code S01-S17")


class FromTriggerIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    trigger: TriggerIn
    steps: list[dict[str, Any]] = Field(min_length=1, max_length=78,
                                        description='[{"type": "send_email", "template_key": ...}, {"type": "wait", "amount": 2, "unit": "days"}, ...]')
    exit_tags: list[str] | None = Field(default=None, max_length=20)
    exit_intent: int | None = Field(default=None, ge=1, le=500)
    reentry: Literal["once", "monthly"] = "once"
    daily_cap: int = Field(default=flows.DEFAULT_DAILY_CAP, ge=1, le=100000)


class FromTriggerOut(BaseModel):
    flow_id: str
    graph: dict[str, Any]
    issues: list[dict[str, Any]]
    simulation: dict[str, Any]


class CatalogOut(BaseModel):
    node_types: list[dict[str, Any]]
    trigger_on: list[str]
    wait_on: list[str]
    events: list[str]
    signals: list[str]
    rep_tasks: list[dict[str, Any]]
    condition_checks: list[str]
    units: list[str]
    reserved_tag_prefixes: list[str]
    limits: dict[str, int]
    emails: list[EmailChoice]
    whatsapp: list[dict[str, Any]]


# --------------------------------------------------------------------------- helpers


def _who(admin: AdminUser) -> str:
    return str(getattr(admin, "email", None) or getattr(admin, "admin_user_id", "") or "admin")


async def _studio_documents() -> list[dict[str, Any]]:
    return await flow_builder.studio_documents()


def _whatsapp() -> list[dict[str, Any]]:
    return sales_whatsapp_templates() or []


async def _email_choices(session: AsyncSession) -> list[EmailChoice]:
    """Emails a flow may send: published studio documents and ready marketing copy."""
    choices = await flow_builder.email_choices(session, documents=await _studio_documents(),
                                               repository=MarketingRepository)
    return [EmailChoice(**choice) for choice in choices]


async def _issues(session: AsyncSession, graph: dict[str, Any]) -> list[dict[str, Any]]:
    emails = [choice.key for choice in await _email_choices(session)]
    return await flow_builder.graph_issues(session, graph, emails=emails)


def _check_size(graph: dict[str, Any]) -> None:
    if len(json.dumps(graph, ensure_ascii=False)) > MAX_GRAPH_BYTES:
        raise HTTPException(status_code=413, detail="the flow is too large")
    if not isinstance(graph.get("nodes"), list) or not isinstance(graph.get("edges", []), list):
        raise HTTPException(status_code=422, detail={"message": "graph needs node and link lists", "errors": []})


async def _load(repo: FlowRepository, flow_id: str) -> dict[str, Any]:
    row = await repo.get(flow_id)
    if row is None:
        raise HTTPException(status_code=404, detail="unknown flow")
    return row


def _forget() -> None:
    from app.modules.marketing.application.flows import forget_live_flows

    forget_live_flows()


# --------------------------------------------------------------------------- routes


@router.get("/catalog", response_model=CatalogOut, summary="What the builder offers: step types, events, emails, templates")
async def flow_catalog(
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_marketing_session),
) -> CatalogOut:
    return CatalogOut(
        **flows.catalog(sales_rep_tasks()),
        emails=await _email_choices(session),
        whatsapp=_whatsapp(),
    )


@router.get("/builtin", response_model=list[BuiltinOut], summary="The built-in automations drawn as flows (read-only)")
async def builtin_flows(_: AdminUser = Depends(_read)) -> list[BuiltinOut]:
    return [BuiltinOut(**b) for b in flows.builtins()]


@router.get("", response_model=list[FlowSummary], summary="Custom flows")
async def list_flows(
    include_archived: bool = False,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_marketing_session),
) -> list[FlowSummary]:
    return [FlowSummary(**row) for row in await FlowRepository(session).list(include_archived=include_archived)]


@router.post("", response_model=FlowCreated, status_code=201, summary="New flow (blank, from a built-in, or a copy)")
async def create_flow(
    body: FlowCreate,
    admin: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_marketing_session),
) -> FlowCreated:
    repo = FlowRepository(session)
    graph = flows.blank_graph()
    if body.from_builtin:
        if body.from_builtin not in AUTOMATIONS:
            raise HTTPException(status_code=404, detail="unknown built-in automation")
        graph = flows.builtin_graph(body.from_builtin)
    elif body.from_flow:
        source = await _load(repo, body.from_flow)
        graph = source["draft"] or graph
    flow_id = secrets.token_hex(6)
    await repo.create(
        flow_id, name=body.name.strip(), description=body.description, graph=graph, by=_who(admin),
        source_builtin=body.from_builtin, daily_cap=flows.DEFAULT_DAILY_CAP,
    )
    logger.info("crm_flow_created", extra={"flow": flow_id, "builtin": body.from_builtin, "by": _who(admin)})
    return FlowCreated(flow_id=flow_id)


@router.post("/from-trigger", response_model=FromTriggerOut, status_code=201,
             summary="New draft flow from a tag or a segment and a list of steps (validated and simulated first)")
async def create_flow_from_trigger(
    body: FromTriggerIn,
    admin: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_marketing_session),
) -> FromTriggerOut:
    try:
        built = await flow_builder.FlowBuilder(session).from_trigger(
            name=body.name, description=body.description,
            trigger=flow_builder.Trigger(body.trigger.kind, body.trigger.value.strip()), steps=body.steps,
            by=_who(admin), exit_tags=body.exit_tags, exit_intent=body.exit_intent, reentry=body.reentry,
            daily_cap=body.daily_cap,
        )
    except flow_builder.FlowBuildError as exc:
        raise HTTPException(status_code=422, detail={"message": str(exc), "errors": exc.issues}) from exc
    logger.info("crm_flow_created_from_trigger", extra={"flow": built.flow_id, "trigger": body.trigger.kind, "by": _who(admin)})
    return FromTriggerOut(flow_id=str(built.flow_id), graph=built.graph, issues=built.issues, simulation=built.simulation)


@router.get("/{flow_id}", response_model=FlowOut, summary="One flow: draft, live version, problems")
async def get_flow(
    flow_id: FlowId,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_marketing_session),
) -> FlowOut:
    row = await _load(FlowRepository(session), flow_id)
    draft = row.get("draft") or flows.blank_graph()
    runs = await MarketingRepository(session).list_marketing_runs(automation=flows.run_automation(flow_id), limit=500)
    return FlowOut(
        **{k: v for k, v in row.items() if k in FlowSummary.model_fields},
        draft=draft,
        published=row.get("published"),
        has_changes=row.get("published") is not None and row.get("published") != draft,
        issues=await _issues(session, draft),
        runs_total=len(runs),
        runs_active=sum(1 for r in runs if r.get("status") == "running"),
    )


@router.put("/{flow_id}/draft", response_model=DraftOut, summary="Save the draft (409 when it changed meanwhile)")
async def save_flow_draft(
    flow_id: FlowId,
    body: DraftIn,
    admin: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_marketing_session),
) -> DraftOut:
    _check_size(body.graph)
    repo = FlowRepository(session)
    await _load(repo, flow_id)
    try:
        revision = await repo.save_draft(
            flow_id, graph=body.graph, base_revision=body.base_revision, by=_who(admin),
            name=body.name.strip() if body.name else None, description=body.description, daily_cap=body.daily_cap,
        )
    except FlowConflict as exc:
        raise HTTPException(status_code=409, detail={"message": "the flow changed meanwhile", "current_revision": exc.current}) from exc
    return DraftOut(draft_revision=revision, issues=await _issues(session, body.graph))


@router.post("/{flow_id}/publish", response_model=PublishOut, summary="New runs use the current draft from now on")
async def publish_flow(
    flow_id: FlowId,
    body: PublishIn,
    admin: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_marketing_session),
) -> PublishOut:
    repo = FlowRepository(session)
    row = await _load(repo, flow_id)
    problems = flows.errors(await _issues(session, row.get("draft") or {}))
    if problems:
        raise HTTPException(status_code=422, detail={"message": "fix the flow before publishing", "errors": problems})
    try:
        version = await repo.publish(flow_id, base_revision=body.base_revision, by=_who(admin), note=body.note)
    except FlowConflict as exc:
        raise HTTPException(status_code=409, detail={"message": "the flow changed meanwhile", "current_revision": exc.current}) from exc
    _forget()
    logger.info("crm_flow_published", extra={"flow": flow_id, "version": version, "by": _who(admin)})
    return PublishOut(published_version=version)


@router.post("/{flow_id}/status", response_model=StatusOut, summary="Pause, resume or archive (runs stop at their next step)")
async def set_flow_status(
    flow_id: FlowId,
    body: StatusIn,
    admin: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_marketing_session),
) -> StatusOut:
    repo = FlowRepository(session)
    row = await _load(repo, flow_id)
    if body.status == "published" and not row.get("published_version"):
        raise HTTPException(status_code=409, detail={"message": "publish the flow first"})
    await repo.set_status(flow_id, body.status, by=_who(admin))
    _forget()
    logger.info("crm_flow_status", extra={"flow": flow_id, "status": body.status, "by": _who(admin)})
    return StatusOut(status=body.status)


@router.get("/{flow_id}/versions", response_model=list[VersionOut], summary="Publish history")
async def flow_versions(
    flow_id: FlowId,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_marketing_session),
) -> list[VersionOut]:
    return [VersionOut(**row) for row in await FlowRepository(session).versions(flow_id)]


@router.get("/{flow_id}/versions/{version}", summary="One published version's graph")
async def flow_version(
    flow_id: FlowId,
    version: int,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_marketing_session),
) -> dict[str, Any]:
    graph = await FlowRepository(session).version(flow_id, version)
    if graph is None:
        raise HTTPException(status_code=404, detail="unknown version")
    return {"flow_id": flow_id, "version": version, "graph": graph}


@router.post("/{flow_id}/restore/{version}", response_model=DraftOut, summary="Copy a published version into the draft")
async def restore_flow_version(
    flow_id: FlowId,
    version: int,
    body: RestoreIn,
    admin: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_marketing_session),
) -> DraftOut:
    repo = FlowRepository(session)
    graph = await repo.version(flow_id, version)
    if graph is None:
        raise HTTPException(status_code=404, detail="unknown version")
    try:
        revision = await repo.save_draft(flow_id, graph=graph, base_revision=body.base_revision, by=_who(admin))
    except FlowConflict as exc:
        raise HTTPException(status_code=409, detail={"message": "the flow changed meanwhile", "current_revision": exc.current}) from exc
    return DraftOut(draft_revision=revision, issues=await _issues(session, graph))


@router.post("/{flow_id}/simulate", response_model=SimulateOut, summary="Dry run for a sample contact (no side effects)")
async def simulate_flow(
    flow_id: FlowId,
    body: SimulateIn,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_marketing_session),
) -> SimulateOut:
    graph = body.graph
    if graph is None:
        graph = (await _load(FlowRepository(session), flow_id)).get("draft") or flows.blank_graph()
    _check_size(graph)
    result = flows.simulate(
        graph, tags=body.tags, intent=body.intent, is_lead=body.is_lead,
        events=[e.model_dump() for e in body.events], email_key=f"sim-{flow_id}",
    )
    return SimulateOut(**result)


@router.get("/{flow_id}/runs", summary="Runs of this flow (newest first)")
async def flow_runs(
    flow_id: FlowId,
    run_status: str | None = Query(default=None, alias="status", max_length=20),
    limit: int = Query(default=100, ge=1, le=500),
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_marketing_session),
) -> list[dict]:
    return await MarketingRepository(session).list_marketing_runs(
        automation=flows.run_automation(flow_id), status=run_status, limit=limit
    )
