"""Assessments: the public quiz (called by the site's server) and the dashboard.

Writes need the site's intake key: every visitor reaches us through Cloudflare, so the per-visitor
rate limit trusts ``X-Visitor-IP``, which only a caller with the key may set.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import Settings, get_settings
from app.modules.identity import AdminUser, require_permissions
from app.modules.identity.domain.scopes import SALES_READ, SALES_WRITE
from app.modules.sales.application.assessments import AssessmentError, AssessmentService, assessments_on
from app.modules.sales.application.needs_export import XLSX_TYPE
from app.modules.sales.infrastructure.assessment_repository import AssessmentRepository
from app.modules.sales.infrastructure.database import get_crm_session
from app.modules.sales.presentation.schemas import AttributionIn
from app.platform.http import read_body, require_intake_key

logger = logging.getLogger("app.crm.assessments")

router = APIRouter(prefix="/crm/assessments", tags=["Assessments"])
admin_router = APIRouter(prefix="/admin/crm/assessments", tags=["Admin assessments"])

_read = require_permissions(SALES_READ, SALES_WRITE)
_write = require_permissions(SALES_WRITE)
MAX_BODY = 64 * 1024
MAX_DRAFT_BODY = 512 * 1024
# Each delivery holds database connections while it talks to Bitrix and Resend. When many people
# finish together the rest wait here instead of emptying the pool for the visitors.
_deliveries = asyncio.Semaphore(3)


def _service(
    # "function": closed before the reply is sent. The default keeps the connection until the
    # background delivery is over.
    session: AsyncSession = Depends(get_crm_session, scope="function"),
    settings: Settings = Depends(get_settings),
) -> AssessmentService:
    return AssessmentService(AssessmentRepository(session), settings)


def _public(settings: Settings = Depends(get_settings)) -> None:
    if not assessments_on(settings):
        raise HTTPException(status_code=404, detail="not_found")


def _http(exc: AssessmentError) -> HTTPException:
    detail: dict[str, Any] = {"code": exc.code}
    if exc.issues:
        detail["errors"] = exc.issues
    if exc.current_revision is not None:
        detail["current_revision"] = exc.current_revision
    return HTTPException(status_code={"not_found": 404, "conflict": 409, "invalid": 422}.get(exc.code, 400), detail=detail)


# --------------------------------------------------------------------------- public


class ProgressIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    respondent: str = Field(max_length=64)
    version_id: str | None = Field(default=None, max_length=64)
    answers: dict[str, str] = Field(default_factory=dict, max_length=100)
    attribution: AttributionIn | None = None


class SubmitIn(ProgressIn):
    contact: dict[str, str] = Field(default_factory=dict, max_length=20)


def _attribution(body: ProgressIn) -> dict[str, Any]:
    if body.attribution is None:
        return {}
    clean = body.attribution.to_domain()  # clips the columns' values
    extra = body.attribution.model_dump(exclude_none=True)
    return {**{k: str(v)[:1000] for k, v in extra.items()},
            **{k: v for k in ("utm_source", "utm_medium", "utm_campaign") if (v := getattr(clean, k))}}


async def _limit(settings: Settings, name: str, ip: str, *, per_minute: int, per_hour: int) -> None:
    """Per visitor IP (an office shares one). Fails open without Redis."""
    from app.core.rate_limiting import RateLimitPolicy, RedisRateLimiter, create_redis_client

    try:
        limiter = RedisRateLimiter(create_redis_client(settings.redis_url))
        result = await limiter.check(policy=RateLimitPolicy(name=f"crm-assessment-{name}", per_minute=per_minute, per_hour=per_hour),
                                     identifiers=[ip or "unknown"])
    except Exception:  # noqa: BLE001
        logger.warning("crm_assessment_rate_limit_unavailable")
        return
    if not result.allowed:
        raise HTTPException(status_code=429, detail="too_many_requests")


async def _deliver(response_id: str, settings: Settings) -> None:
    try:
        async with _deliveries:
            await deliver_response(response_id, settings)
    except Exception:  # noqa: BLE001 - stored already; the worker retries
        logger.exception("crm_assessment_delivery_failed", extra={"response_id": response_id})


async def deliver_response(response_id: str, settings: Settings) -> None:
    """Lead, team email and result email of a finished attempt (also called by the worker)."""
    from app.modules.messaging.application.services import NotificationService
    from app.modules.messaging.infrastructure.resend_adapter import ResendEmailSender
    from app.modules.sales.infrastructure.database import crm_session
    from app.modules.sales.infrastructure.repositories import CrmRepository
    from app.modules.sales.presentation.router import _notify_submission

    async def after(submission_id: str) -> None:
        await _notify_submission(submission_id, settings)

    async with crm_session() as session:
        await AssessmentService(AssessmentRepository(session), settings).deliver(
            response_id, forms=CrmRepository(session), after_submission=after,
            sender=NotificationService(ResendEmailSender(settings)),
        )


@router.get("", dependencies=[Depends(_public)], summary="Published assessments")
async def list_public(service: AssessmentService = Depends(_service)) -> dict:
    return {"items": await service.public_list()}


@router.get("/results/{token}", dependencies=[Depends(_public)], summary="A private result")
async def get_result(token: str, service: AssessmentService = Depends(_service)) -> dict:
    try:
        return await service.result(token)
    except AssessmentError as exc:
        raise _http(exc) from exc


@router.get("/{slug}", dependencies=[Depends(_public)], summary="One published assessment, without the points")
async def get_public(slug: str, service: AssessmentService = Depends(_service)) -> dict:
    try:
        return await service.public_view(slug)
    except AssessmentError as exc:
        raise _http(exc) from exc


@router.put("/{slug}/progress", dependencies=[Depends(_public)], summary="Save the answers given so far")
async def save_progress(
    slug: str,
    body: ProgressIn,
    x_intake_key: str | None = Header(default=None, alias="X-Intake-Key"),
    x_visitor_ip: str | None = Header(default=None, alias="X-Visitor-IP", max_length=64),
    service: AssessmentService = Depends(_service),
    settings: Settings = Depends(get_settings),
) -> dict:
    require_intake_key(settings, x_intake_key)
    await _limit(settings, "progress", x_visitor_ip or "", per_minute=240, per_hour=6000)
    try:
        return await service.save_progress(slug, respondent=body.respondent, version_id=body.version_id, answers=body.answers,
                                           attribution=_attribution(body), source_ip=x_visitor_ip)
    except AssessmentError as exc:
        raise _http(exc) from exc


@router.post("/{slug}/submit", dependencies=[Depends(_public)], summary="Finish: answers + contact details -> the result")
async def submit(
    slug: str,
    body: SubmitIn,
    background: BackgroundTasks,
    x_intake_key: str | None = Header(default=None, alias="X-Intake-Key"),
    x_visitor_ip: str | None = Header(default=None, alias="X-Visitor-IP", max_length=64),
    service: AssessmentService = Depends(_service),
    settings: Settings = Depends(get_settings),
) -> dict:
    """422 ``errors`` point at ``/answers/<question>`` or ``/contact/<field>``."""
    require_intake_key(settings, x_intake_key)
    await _limit(settings, "submit", x_visitor_ip or "", per_minute=20, per_hour=100)
    try:
        reply, response_id = await service.submit(
            slug, respondent=body.respondent, version_id=body.version_id, answers=body.answers, contact=body.contact,
            attribution=_attribution(body), source_ip=x_visitor_ip,
        )
    except AssessmentError as exc:
        raise _http(exc) from exc
    if response_id:
        background.add_task(_deliver, response_id, settings)
    return reply


# --------------------------------------------------------------------------- dashboard: editing


class TeamSettingsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    notify: list[Annotated[str, Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=320)]] = Field(default_factory=list, max_length=10)
    assigned_by_id: int | None = Field(default=None, ge=1)


class CreateIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    slug: str = Field(min_length=1, max_length=60)
    copy_from: str | None = None


class UpdateIn(BaseModel):
    base_revision: int = Field(ge=1)
    slug: str | None = Field(default=None, max_length=60)
    draft: dict[str, Any] | None = None
    settings: TeamSettingsIn | None = None


class PublishIn(BaseModel):
    base_revision: int = Field(ge=1)


class StatusIn(BaseModel):
    status: Literal["draft", "archived"]


def _who(admin: AdminUser) -> str:
    return f"admin:{getattr(admin, 'email', '')}"


async def _small_enough(request: Request) -> None:
    await read_body(request, MAX_DRAFT_BODY)


@admin_router.get("")
async def list_assessments(_: AdminUser = Depends(_read), service: AssessmentService = Depends(_service)) -> dict:
    return {"items": await service.admin_list()}


@admin_router.post("", status_code=201)
async def create_assessment(body: CreateIn, admin: AdminUser = Depends(_write), service: AssessmentService = Depends(_service)) -> dict:
    try:
        return await service.create(title=body.title.strip(), slug=body.slug, copy_from=body.copy_from, by=_who(admin))
    except AssessmentError as exc:
        raise _http(exc) from exc


@admin_router.get("/{assessment_id}")
async def get_assessment(assessment_id: UUID, _: AdminUser = Depends(_read), service: AssessmentService = Depends(_service)) -> dict:
    try:
        return await service.admin_get(str(assessment_id))
    except AssessmentError as exc:
        raise _http(exc) from exc


@admin_router.put("/{assessment_id}", dependencies=[Depends(_small_enough)])
async def update_assessment(assessment_id: UUID, body: UpdateIn, admin: AdminUser = Depends(_write),
                            service: AssessmentService = Depends(_service)) -> dict:
    """Saves the draft. The public page changes only on publish."""
    try:
        return await service.update(str(assessment_id), base_revision=body.base_revision, slug=body.slug, draft=body.draft,
                                    settings=body.settings.model_dump() if body.settings else None, by=_who(admin))
    except AssessmentError as exc:
        raise _http(exc) from exc


@admin_router.post("/{assessment_id}/publish")
async def publish_assessment(assessment_id: UUID, body: PublishIn, admin: AdminUser = Depends(_write),
                             service: AssessmentService = Depends(_service)) -> dict:
    try:
        return await service.publish(str(assessment_id), base_revision=body.base_revision, by=_who(admin))
    except AssessmentError as exc:
        raise _http(exc) from exc


@admin_router.post("/{assessment_id}/status")
async def set_assessment_status(assessment_id: UUID, body: StatusIn, admin: AdminUser = Depends(_write),
                                service: AssessmentService = Depends(_service)) -> dict:
    """``draft`` takes it off the site, ``archived`` also sets it aside. Results stay readable."""
    try:
        return await service.set_status(str(assessment_id), body.status, _who(admin))
    except AssessmentError as exc:
        raise _http(exc) from exc


# --------------------------------------------------------------------------- dashboard: answers


def _filters(
    version_id: UUID | None = None,
    team_size: str | None = Query(default=None, max_length=40),
    level: str | None = Query(default=None, max_length=40),
    source: str | None = Query(default=None, max_length=200),
    question: str | None = Query(default=None, max_length=40),
    option: str | None = Query(default=None, max_length=40),
) -> dict[str, Any]:
    """``question`` + ``option``: only people who gave that answer. ``source`` "(none)" = no utm_source."""
    if bool(question) != bool(option):
        raise HTTPException(status_code=422, detail="question and option go together")
    return {"version_id": str(version_id) if version_id else None, "team_size": team_size, "level_id": level,
            "source": source, "question": question, "option": option}


From = Annotated[date | None, Query(alias="from")]
To = Annotated[date | None, Query(alias="to")]


@admin_router.get("/{assessment_id}/analytics")
async def assessment_analytics(assessment_id: UUID, first: From = None, last: To = None, filters: dict = Depends(_filters),
                               _: AdminUser = Depends(_read), service: AssessmentService = Depends(_service)) -> dict:
    """Default: the last 30 days (Riyadh)."""
    try:
        return await service.analytics(str(assessment_id), first=first, last=last, filters=filters)
    except AssessmentError as exc:
        raise _http(exc) from exc


@admin_router.get("/{assessment_id}/responses")
async def assessment_responses(
    assessment_id: UUID, first: From = None, last: To = None, filters: dict = Depends(_filters),
    status: Literal["started", "completed"] | None = None, search: str | None = Query(default=None, max_length=100),
    limit: Annotated[int, Query(ge=1, le=200)] = 50, offset: Annotated[int, Query(ge=0)] = 0,
    _: AdminUser = Depends(_read), service: AssessmentService = Depends(_service),
) -> dict:
    try:
        return await service.responses(str(assessment_id), first=first, last=last, limit=limit, offset=offset,
                                       filters={**filters, "status": status, "search": search})
    except AssessmentError as exc:
        raise _http(exc) from exc


@admin_router.get("/{assessment_id}/responses/{response_id}")
async def assessment_response(assessment_id: UUID, response_id: UUID, _: AdminUser = Depends(_read),
                              service: AssessmentService = Depends(_service)) -> dict:
    try:
        return await service.response(str(assessment_id), str(response_id))
    except AssessmentError as exc:
        raise _http(exc) from exc


@admin_router.get("/{assessment_id}/export")
async def export_assessment(
    assessment_id: UUID, first: From = None, last: To = None, filters: dict = Depends(_filters),
    status: Literal["started", "completed"] | None = None, search: str | None = Query(default=None, max_length=100),
    _: AdminUser = Depends(_read), service: AssessmentService = Depends(_service),
) -> Response:
    try:
        body, name = await service.export(str(assessment_id), first=first, last=last, filters={**filters, "status": status, "search": search})
    except AssessmentError as exc:
        raise _http(exc) from exc
    return Response(content=body, media_type=XLSX_TYPE,
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})
