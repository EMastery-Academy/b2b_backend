"""Server-to-server CRM endpoints: lead intake (landing page), the CRM outbound webhook and
landing-page forms. Marketing's endpoints on the same /crm prefix (visitors, ActiveCampaign
webhooks, unsubscribe, tracked clicks) live in marketing/presentation/router.py."""

from __future__ import annotations

import logging

import json
from typing import Literal
from urllib.parse import parse_qsl

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Request, status
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import Settings, get_settings
from app.core.errors import IntegrationUnavailableError
from app.modules.integrations.domain.errors import CrmNotConfigured
from app.modules.integrations.infrastructure.registry import crm_ready, get_crm_provider
from app.modules.sales.application.services import (
    CrmEventService,
    CrmRouter,
    LeadIntakeService,
)
from app.modules.sales.infrastructure.database import get_crm_session
from app.modules.sales.infrastructure.repositories import CrmRepository
from app.modules.sales.infrastructure.temporal import LazyCrmStarter
from app.modules.sales.presentation.schemas import LeadIntakeIn, LeadIntakeOut, WebhookAck
from app.platform.http import parse_form_body, read_body, require_intake_key

logger = logging.getLogger("app.crm.router")

router = APIRouter(prefix="/crm", tags=["CRM"])


@router.post(
    "/leads",
    response_model=LeadIntakeOut,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Capture a B2B Sales Academy lead (called by the landing-page server, not browsers)",
)
async def submit_lead(
    body: LeadIntakeIn,
    x_intake_key: str | None = Header(default=None, alias="X-Intake-Key"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=100),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> LeadIntakeOut:
    require_intake_key(settings, x_intake_key)
    if body.hp:  # honeypot: accept silently, store nothing
        return LeadIntakeOut(lead_id=None, status="skipped")
    service = LeadIntakeService(CrmRepository(session), LazyCrmStarter(settings), settings)
    result = await service.submit(
        body.to_domain(),
        idempotency_key=idempotency_key,
        payload=body.model_dump(mode="json", by_alias=True, exclude={"hp"}),
    )
    logger.info(
        "crm_lead_intake",
        extra={"lead_id": result.lead_id, "lead_created": result.created, "workflow_started": result.workflow_started},
    )
    return LeadIntakeOut(lead_id=result.lead_id, status="accepted" if result.created else "duplicate")


@router.post(
    "/webhooks/crm",
    response_model=WebhookAck,
    summary="CRM outbound webhook (the selected CRM_PROVIDER's lead/deal change events)",
)
@router.post(
    "/webhooks/bitrix24",
    response_model=WebhookAck,
    summary="Bitrix24 outbound webhook (ONCRMLEAD*/ONCRMDEAL*); same handler as /webhooks/crm",
)
async def crm_webhook(
    request: Request,
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> WebhookAck:
    body = await read_body(request, settings.crm_webhook_max_payload_bytes)
    payload: object = body
    if "application/json" in request.headers.get("content-type", ""):
        try:
            payload = json.loads(body or b"{}")
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="invalid JSON") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="invalid payload")
    if not settings.crm_enabled or not crm_ready(settings):
        return WebhookAck(status="disabled")
    try:
        crm = get_crm_provider(settings)
    except (CrmNotConfigured, IntegrationUnavailableError):
        return WebhookAck(status="disabled")
    if not crm.verify_webhook(payload):  # type: ignore[arg-type]
        logger.warning("crm_webhook_rejected", extra={"provider": crm.name})
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid application token")
    events = crm.parse_webhook(payload)  # type: ignore[arg-type]
    if not events:
        # The portal's outbound webhook may also carry task/other events: acknowledge quietly.
        return WebhookAck(status="ignored")
    repo = CrmRepository(session)
    service = CrmEventService(repo, CrmRouter(repo, crm, LazyCrmStarter(settings), settings))
    outcome = "ignored"
    for event in events:
        outcome = await service.receive(event)
    return WebhookAck(status=outcome)


# --------------------------------------------------------------------------- landing-page forms


async def _notify_submission(submission_id: str, settings: Settings) -> None:
    """After the 2xx: email the team, create the CRM lead (webhook → app proxy), tell marketing
    (``sales.form_submitted``: the ActiveCampaign contact), forward.
    Failures are retried by the CRM worker."""
    from app.modules.sales.application.forms import FormNotifier
    from app.modules.sales.infrastructure.database import crm_session
    from app.modules.messaging.application.services import NotificationService
    from app.modules.messaging.infrastructure.resend_adapter import ResendEmailSender

    try:
        async with crm_session() as session:
            repo = CrmRepository(session)
            row = await repo.get_form_submission(submission_id)
            if row is None:
                return
            notifier = FormNotifier(repo, NotificationService(ResendEmailSender(settings)), settings)
            await notifier.notify(row)
            await notifier.sync_bitrix(row)
            await notifier.publish_marketing(row)
            await notifier.forward(row)
    except Exception:  # noqa: BLE001 - stored already; the worker retries the notification
        logger.exception("crm_form_post_processing_failed", extra={"submission_id": submission_id})


@router.post(
    "/forms/{form_key}",
    summary="Landing-page form webhook (Framer): store the submission and notify the sales team",
)
async def submit_form(
    form_key: str,
    request: Request,
    background: BackgroundTasks,
    framer_signature: str | None = Header(default=None, alias="Framer-Signature"),
    submission_id: str | None = Header(default=None, alias="Framer-Webhook-Submission-Id", max_length=120),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    from app.modules.sales.application.forms import forms_for
    from app.modules.sales.domain.forms import extract_contact, verify_framer_signature

    form = forms_for(settings).get(form_key)
    if form is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown form")
    if not form.secret:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Form webhook secret is not configured")
    body = await read_body(request, settings.crm_form_max_payload_bytes)
    if not verify_framer_signature(form.secret, body, submission_id or "", framer_signature):
        logger.warning("crm_form_signature_rejected", extra={"form": form_key})
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid signature")
    payload = parse_form_body(body, request.headers.get("content-type", ""))
    forwarded = request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    row, created = await CrmRepository(session).insert_form_submission(
        form_key=form_key,
        external_id=submission_id,
        payload=payload,
        contact=extract_contact(payload),
        source_ip=forwarded or (request.client.host if request.client else None),
        user_agent=request.headers.get("user-agent"),
    )
    if created:
        background.add_task(_notify_submission, str(row["submission_id"]), settings)
    logger.info("crm_form_submission", extra={"form": form_key, "stored": created})
    return {"status": "accepted" if created else "duplicate", "submission_id": str(row["submission_id"])}


PUBLIC_FORM_POLICY_NAME = "crm-public-form"
HONEYPOT_FIELDS = ("website", "hp", "_gotcha")


async def _public_rate_limited(settings: Settings, form_key: str, ip: str) -> bool:
    """5/min, 30/h per IP and form. Fails open when Redis is down (the form must keep working)."""
    from app.core.rate_limiting import RateLimitPolicy, RedisRateLimiter, create_redis_client

    try:
        limiter = RedisRateLimiter(create_redis_client(settings.redis_url))
        result = await limiter.check(
            policy=RateLimitPolicy(name=PUBLIC_FORM_POLICY_NAME, per_minute=5, per_hour=30),
            identifiers=[f"{form_key}:{ip or 'unknown'}"],
        )
        return not result.allowed
    except Exception:  # noqa: BLE001
        logger.warning("crm_public_form_rate_limit_unavailable")
        return False


@router.post(
    "/forms/{form_key}/submit",
    summary="Browser form submission (pages without a signing backend): origin allowlist, honeypot, rate limit",
)
async def submit_public_form(
    form_key: str,
    request: Request,
    background: BackgroundTasks,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=100),
    submission_ref: str | None = Query(default=None, alias="id", max_length=100, pattern=r"^[A-Za-z0-9_-]{8,100}$"),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
):
    """Answers ``{"ok": true}`` like the support team's lead.php, so the page can treat both alike.

    Send ``Content-Type: text/plain`` with a JSON body to avoid a CORS preflight."""
    from fastapi.responses import JSONResponse

    from app.modules.sales.application.forms import forms_for
    from app.modules.sales.domain.forms import extract_contact

    origin = (request.headers.get("origin") or "").rstrip("/")
    form = forms_for(settings).get(form_key)
    allowed = form is not None and form.public and origin in form.allowed_origins
    cors = {"Access-Control-Allow-Origin": origin, "Vary": "Origin"} if allowed else {}

    def reply(code: int, body: dict) -> JSONResponse:
        return JSONResponse(body, status_code=code, headers=cors)

    if form is None or not form.public:
        return reply(404, {"ok": False, "error": "Unknown form"})
    if not allowed:
        logger.warning("crm_public_form_origin_rejected", extra={"form": form_key, "origin": origin[:100]})
        return reply(403, {"ok": False, "error": "Origin not allowed"})
    body = await read_body(request, settings.crm_form_max_payload_bytes)
    try:
        payload = json.loads(body or b"{}")
    except ValueError:
        payload = dict(parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True))
    if not isinstance(payload, dict):
        return reply(400, {"ok": False, "error": "Expected an object"})
    if any(str(payload.get(name) or "").strip() for name in HONEYPOT_FIELDS):
        return reply(200, {"ok": True})  # bot: accept silently, store nothing
    payload = {k: v for k, v in payload.items() if k not in HONEYPOT_FIELDS}
    contact = extract_contact(payload)
    if not (contact.get("email") or contact.get("phone")):
        return reply(422, {"ok": False, "error": "Invalid fields", "fields": ["email", "phone"]})
    ip = request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    ip = ip or (request.client.host if request.client else "")
    if await _public_rate_limited(settings, form_key, ip):
        return reply(429, {"ok": False, "error": "Too many requests"})
    row, created = await CrmRepository(session).insert_form_submission(
        form_key=form_key,
        external_id=idempotency_key or submission_ref,
        payload=payload,
        contact=contact,
        source_ip=ip,
        user_agent=request.headers.get("user-agent"),
        channel="browser",
    )
    if created:
        background.add_task(_notify_submission, str(row["submission_id"]), settings)
    logger.info("crm_public_form_submission", extra={"form": form_key, "stored": created})
    return reply(200, {"ok": True, "submission_id": str(row["submission_id"])})


# --------------------------------------------------------------------------- company pages (public)


@router.get(
    "/pages/{page_hash}",
    summary="A personalized company page (price offer / onboarding) for the B2B landing",
)
async def get_company_page(
    page_hash: str,
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Public: the 12-character hash is the only key. Unknown, revoked or disabled -> 404.

    Every kind carries the company's ``brand``; needs pages also carry ``needs`` (form, copy and
    the saved answers)."""
    from app.modules.sales.application.company_pages import pages_on

    if not pages_on(settings):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")
    view = await _needs_service(session, settings).public_view(page_hash)
    if view is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")
    return view


async def _handle_page_view(page_hash: str, settings: Settings) -> None:
    from app.modules.sales.application.company_pages import CompanyPageService
    from app.modules.sales.infrastructure.database import crm_session

    try:
        crm = get_crm_provider(settings) if crm_ready(settings) else None
        async with crm_session() as session:
            outcome = await CompanyPageService(CrmRepository(session), crm, settings).viewed(page_hash)
        logger.info("crm_company_page_view", extra={"outcome": outcome})
    except Exception:  # noqa: BLE001 - a view beacon never fails the page
        logger.exception("crm_company_page_view_crashed")


@router.post(
    "/pages/{page_hash}/view",
    response_model=WebhookAck,
    status_code=status.HTTP_202_ACCEPTED,
    summary="The customer opened their company page (view beacon)",
)
async def company_page_viewed(
    page_hash: str,
    background: BackgroundTasks,
    settings: Settings = Depends(get_settings),
) -> WebhookAck:
    from app.modules.sales.application.company_pages import pages_on
    from app.modules.sales.domain.offer_pricing import HASH_RE

    if pages_on(settings) and HASH_RE.match(page_hash or ""):
        background.add_task(_handle_page_view, page_hash, settings)
    return WebhookAck(status="accepted")


# --------------------------------------------------------------------------- needs pages (public)

NEEDS_POLICY_NAME = "crm-needs-page"
NEEDS_MAX_BODY = 64 * 1024


def _needs_service(session: AsyncSession, settings: Settings, crm=None):
    from app.modules.sales.application.needs_pages import NeedsPageService
    from app.modules.sales.infrastructure.needs_repository import NeedsRepository

    return NeedsPageService(CrmRepository(session), NeedsRepository(session), crm, settings)


def _client_ip(request: Request) -> str:
    ip = request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    return ip or (request.client.host if request.client else "")


async def _needs_rate_limited(settings: Settings, page_hash: str, ip: str, *, submit: bool = False,
                              export: bool = False) -> bool:
    """Autosave: 60/min, 1500/h per IP and page; submit: 5/min, 20/h; export (PDF/Excel): 10/min,
    60/h. Fails open without Redis."""
    from app.core.rate_limiting import RateLimitPolicy, RedisRateLimiter, create_redis_client

    try:
        limiter = RedisRateLimiter(create_redis_client(settings.redis_url))
        if export:
            policy = RateLimitPolicy(name=f"{NEEDS_POLICY_NAME}-export", per_minute=10, per_hour=60)
        elif submit:
            policy = RateLimitPolicy(name=f"{NEEDS_POLICY_NAME}-submit", per_minute=5, per_hour=20)
        else:
            policy = RateLimitPolicy(name=NEEDS_POLICY_NAME, per_minute=60, per_hour=1500)
        result = await limiter.check(policy=policy, identifiers=[f"{page_hash}:{ip or 'unknown'}"])
        return not result.allowed
    except Exception:  # noqa: BLE001
        logger.warning("crm_needs_rate_limit_unavailable")
        return False


async def _needs_body(request: Request) -> dict:
    body = await read_body(request, NEEDS_MAX_BODY)
    try:
        payload = json.loads(body or b"{}")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="invalid_json") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="expected_object")
    return payload


def _needs_http(exc) -> HTTPException:
    mapping = {"not_found": 404, "locked": 409, "conflict": 409, "invalid": 422}
    code = mapping.get(exc.code, 400)
    detail: dict = {"code": exc.code}
    if exc.issues:
        detail["errors"] = exc.issues
    if exc.current_revision is not None:
        detail["current_revision"] = exc.current_revision
    return HTTPException(status_code=code, detail=detail)


async def _notify_needs(page_hash: str, settings: Settings, update: bool = False) -> None:
    from app.modules.sales.infrastructure.database import crm_session

    try:
        crm = get_crm_provider(settings) if crm_ready(settings) else None
        async with crm_session() as session:
            await _needs_service(session, settings, crm).notify(page_hash, update=update)
    except Exception:  # noqa: BLE001 - the answers are stored; the dashboard shows them anyway
        logger.exception("crm_needs_notify_crashed", extra={"hash": page_hash})


@router.put("/pages/{page_hash}/needs/draft", summary="Autosave the company's needs-analysis answers (partial)")
async def save_needs_draft(
    page_hash: str,
    request: Request,
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Body ``{answers, current_step, base_revision}``, or ``{merge: true, patch, cleared, current_step}``
    (several people on one form: only changed answers; the reply carries everyone's ``answers``).
    409 ``conflict`` (another tab saved first: ``current_revision``) or ``locked`` (already submitted)."""
    from app.modules.sales.application.needs_pages import NeedsError, needs_on

    if not needs_on(settings):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")
    payload = await _needs_body(request)
    if str(payload.get("hp") or payload.get("website") or "").strip():
        return {"status": "saved", "revision": int(payload.get("base_revision") or 0), "issues": []}
    ip = _client_ip(request)
    if await _needs_rate_limited(settings, page_hash, ip, submit=False):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="too_many_requests")
    try:
        base = int(payload.get("base_revision") or 0)
    except (TypeError, ValueError):
        base = 0
    step = str(payload.get("current_step") or "")[:40] or None
    try:
        if payload.get("merge"):
            return await _needs_service(session, settings).merge_draft(
                page_hash, patch=payload.get("patch"), cleared=payload.get("cleared"), current_step=step, source_ip=ip,
            )
        return await _needs_service(session, settings).save_draft(
            page_hash, answers=payload.get("answers") or {}, current_step=step, base_revision=base, source_ip=ip,
        )
    except NeedsError as exc:
        raise _needs_http(exc) from exc


@router.post("/pages/{page_hash}/needs/submit", summary="Submit the company's needs-analysis answers")
async def submit_needs(
    page_hash: str,
    request: Request,
    background: BackgroundTasks,
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Body ``{answers, current_step}``. 422 with ``errors`` (JSON paths) when required answers
    are missing. The form stays open after it is sent: a later submit (more answers from a colleague)
    answers ``updated`` and the team is told again."""
    from app.modules.sales.application.needs_pages import NeedsError, needs_on

    if not needs_on(settings):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")
    payload = await _needs_body(request)
    if str(payload.get("hp") or payload.get("website") or "").strip():
        return {"status": "submitted"}
    ip = _client_ip(request)
    if await _needs_rate_limited(settings, page_hash, ip, submit=True):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="too_many_requests")
    try:
        result = await _needs_service(session, settings).submit(
            page_hash, answers=payload.get("answers") or {}, current_step=str(payload.get("current_step") or "")[:40] or None,
            source_ip=ip,
        )
    except NeedsError as exc:
        raise _needs_http(exc) from exc
    first, updated = result.pop("first", False), result.pop("updated", False)
    if first or updated:
        background.add_task(_notify_needs, page_hash, settings, updated)
    return result


@router.get("/pages/{page_hash}/needs/export", summary="The company downloads its needs-analysis answers")
async def export_needs(
    page_hash: str,
    request: Request,
    format: Literal["xlsx", "pdf"] = "pdf",  # noqa: A002 - the query parameter's name
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
):
    """PDF (in the company's brand) or Excel of what was saved so far: whoever holds the link owns
    these answers. Live pages only; 404 until something is saved."""
    from fastapi.responses import Response

    from app.modules.sales.application import needs_export
    from app.modules.sales.application.needs_pages import NeedsError

    if await _needs_rate_limited(settings, page_hash, _client_ip(request), export=True):
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="rate_limited")
    try:
        report = await _needs_service(session, settings).export_report(page_hash, public=True)
    except NeedsError as exc:
        raise _needs_http(exc) from exc
    body, media, name = await needs_export.render(report, format)
    return Response(content=body, media_type=media, headers={
        "Content-Disposition": f'attachment; filename="{name}"',
        "Cache-Control": "private, no-store",
        "X-Robots-Tag": "noindex, nofollow",
        "X-Content-Type-Options": "nosniff",
    })


@router.get("/brands/{brand_id}/logo", summary="A company's logo on its pages")
async def company_brand_logo(
    brand_id: str,
    request: Request,
    session: AsyncSession = Depends(get_crm_session),
):
    """The stored logo (PNG / WebP / JPEG). Cached for a year: the URL carries ``?v=<etag>``."""
    from uuid import UUID

    from fastapi.responses import Response

    from app.modules.sales.infrastructure.needs_repository import NeedsRepository

    try:
        UUID(brand_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found") from exc
    logo = await NeedsRepository(session).get_brand_logo(brand_id)
    if logo is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")
    data, content_type, etag = logo
    headers = {
        "ETag": f'"{etag}"',
        "Cache-Control": "public, max-age=31536000, immutable",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'",
    }
    if request.headers.get("if-none-match", "").strip('"') == etag:
        return Response(status_code=304, headers=headers)
    return Response(content=data, media_type=content_type, headers=headers)
