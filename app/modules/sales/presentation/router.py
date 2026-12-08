"""Server-to-server CRM endpoints: lead intake (landing page), the CRM outbound webhook,
ActiveCampaign automation webhooks and landing-page forms."""

from __future__ import annotations

import hmac
import logging

import json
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
from app.modules.sales.presentation.schemas import LeadIntakeIn, LeadIntakeOut, VisitorIn, WebhookAck

logger = logging.getLogger("app.crm.router")

router = APIRouter(prefix="/crm", tags=["CRM"])


def _require_intake_key(settings: Settings, provided: str | None) -> None:
    expected = settings.crm_intake_key or ""
    if not expected:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="CRM intake is not configured")
    if not provided or not hmac.compare_digest(provided.encode(), expected.encode()):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid intake key")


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
    _require_intake_key(settings, x_intake_key)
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


async def _handle_visitor(payload: dict, settings: Settings) -> None:
    from app.modules.sales.application.marketing import KnownVisitorService
    from app.modules.sales.infrastructure.database import crm_session

    try:
        async with crm_session() as session:
            outcome = await KnownVisitorService(CrmRepository(session), settings).handle(payload)
        logger.info("crm_visitor_outcome", extra={"outcome": outcome})
    except Exception:  # noqa: BLE001 - best effort; the visitor can still book
        logger.exception("crm_visitor_crashed")


@router.post(
    "/visitors",
    response_model=WebhookAck,
    status_code=status.HTTP_202_ACCEPTED,
    summary="A landing visitor left an email before booking (stage «known»): ActiveCampaign contact only",
)
async def submit_visitor(
    body: VisitorIn,
    background: BackgroundTasks,
    x_intake_key: str | None = Header(default=None, alias="X-Intake-Key"),
    settings: Settings = Depends(get_settings),
) -> WebhookAck:
    from app.modules.sales.application.marketing_automations import automations_on

    _require_intake_key(settings, x_intake_key)
    if not settings.crm_enabled or not (settings.activecampaign_b2b_enabled or automations_on(settings)):
        return WebhookAck(status="disabled")
    background.add_task(_handle_visitor, body.model_dump(mode="json", by_alias=True), settings)
    return WebhookAck(status="accepted")


async def _read_body(request: Request, max_bytes: int) -> bytes:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > max_bytes:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="Payload too large")
    body = await request.body()
    if len(body) > max_bytes:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="Payload too large")
    return body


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
    body = await _read_body(request, settings.crm_webhook_max_payload_bytes)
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


# --------------------------------------------------------------------------- ActiveCampaign signals


async def _handle_sales_signal(signal: str, email: str, payload: dict, settings: Settings) -> None:
    from app.modules.sales.application.marketing import SalesSignalService
    from app.modules.sales.infrastructure.database import crm_session

    try:
        async with crm_session() as session:
            outcome = await SalesSignalService(CrmRepository(session), settings).handle(signal, email, payload)
        logger.info("crm_ac_signal_outcome", extra={"signal": signal, "outcome": outcome})
    except Exception:  # noqa: BLE001 - AC does not retry; the log is the record
        logger.exception("crm_ac_signal_crashed", extra={"signal": signal})


@router.post(
    "/webhooks/activecampaign/{signal}",
    response_model=WebhookAck,
    status_code=status.HTTP_202_ACCEPTED,
    summary="ActiveCampaign automation webhook: a sales signal (high_intent, reengaged, proposal_inactive) "
    "becomes a task for the lead's rep in Bitrix",
)
async def activecampaign_webhook(
    signal: str,
    request: Request,
    background: BackgroundTasks,
    token: str | None = Query(default=None, max_length=200),
    settings: Settings = Depends(get_settings),
) -> WebhookAck:
    from app.modules.sales.application.marketing import contact_email
    from app.modules.sales.domain.marketing import SALES_SIGNALS

    expected = settings.activecampaign_b2b_webhook_token or ""
    if not expected:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="ActiveCampaign webhook is not configured")
    if not token or not hmac.compare_digest(token.encode(), expected.encode()):
        logger.warning("crm_ac_webhook_rejected", extra={"signal": signal[:40]})
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
    if signal not in SALES_SIGNALS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown signal")
    body = await _read_body(request, settings.crm_webhook_max_payload_bytes)
    payload = _parse_form_body(body, request.headers.get("content-type", ""))
    email = contact_email(payload)
    if not email:
        return WebhookAck(status="ignored")
    if not settings.crm_enabled or not crm_ready(settings):
        return WebhookAck(status="disabled")
    background.add_task(_handle_sales_signal, signal, email, payload, settings)
    return WebhookAck(status="accepted")


# --------------------------------------------------------------------------- landing-page forms


async def _notify_submission(submission_id: str, settings: Settings) -> None:
    """After the 2xx: email the team, create the Bitrix lead (webhook → app proxy), mirror the
    contact to ActiveCampaign, forward.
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
            await notifier.sync_activecampaign(row)
            await notifier.forward(row)
    except Exception:  # noqa: BLE001 - stored already; the worker retries the notification
        logger.exception("crm_form_post_processing_failed", extra={"submission_id": submission_id})


def _parse_form_body(body: bytes, content_type: str) -> dict:
    if "application/x-www-form-urlencoded" in (content_type or ""):
        return dict(parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True))
    try:
        payload = json.loads(body or b"{}")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Expected a JSON object")
    return payload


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
    body = await _read_body(request, settings.crm_form_max_payload_bytes)
    if not verify_framer_signature(form.secret, body, submission_id or "", framer_signature):
        logger.warning("crm_form_signature_rejected", extra={"form": form_key})
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid signature")
    payload = _parse_form_body(body, request.headers.get("content-type", ""))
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
    body = await _read_body(request, settings.crm_form_max_payload_bytes)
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


# --------------------------------------------------------------------------- unsubscribe (marketing emails)

_UNSUB_PAGE = """<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<title>{title}</title></head>
<body style="margin:0;font-family:'IBM Plex Sans Arabic',Tahoma,Arial,sans-serif;background:#f6f6f7;color:#111;">
<main style="max-width:520px;margin:64px auto;padding:36px 28px;background:#fff;border-radius:20px;text-align:right;">
<div style="font-size:14px;font-weight:700;color:#ff6555;">ماستري أكاديمي للأعمال</div>
<h1 style="font-size:24px;margin:12px 0 16px;">{title}</h1>
<p style="font-size:16px;line-height:1.9;color:#444;">{body}</p>{form}
</main></body></html>"""


def _unsub_html(title: str, body: str, form: str = "", code: int = 200):
    from fastapi.responses import HTMLResponse

    return HTMLResponse(_UNSUB_PAGE.format(title=title, body=body, form=form), status_code=code,
                        headers={"Cache-Control": "no-store"})


def _unsub_email(settings: Settings, token: str) -> str | None:
    from app.modules.sales.domain.unsubscribe import read_token

    secret = settings.crm_unsubscribe_secret
    return read_token(secret, token) if secret else None


@router.get("/unsubscribe", include_in_schema=False)
async def unsubscribe_page(t: str = Query(default="", max_length=600), settings: Settings = Depends(get_settings)):
    """Confirmation page. GET never unsubscribes: mail scanners open links on their own."""
    import html

    if _unsub_email(settings, t) is None:
        return _unsub_html("الرابط غير صالح", "تعذّر التحقق من رابط إلغاء الاشتراك. ردّوا على أي رسالة منا ونوقفها لكم.", code=400)
    form = (
        f'<form method="post" action="?t={html.escape(t)}">'
        '<button type="submit" style="margin-top:12px;padding:14px 30px;border:0;border-radius:999px;'
        'background:#111;color:#fff;font-size:16px;font-weight:700;cursor:pointer;">إلغاء الاشتراك</button></form>'
    )
    return _unsub_html(
        "إلغاء الاشتراك",
        "بإلغاء الاشتراك ما بتوصلكم رسائل المتابعة والنصائح من أكاديمية المبيعات. "
        "رسائل مواعيدكم المؤكدة وعروضكم تبقى كما هي.",
        form,
    )


@router.post("/unsubscribe", include_in_schema=False)
async def unsubscribe(
    t: str = Query(default="", max_length=600),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
):
    """The button on the page, or a mail client's RFC 8058 one-click request (List-Unsubscribe-Post)."""
    from app.modules.sales.domain.automation_matrix import Tag

    email = _unsub_email(settings, t)
    if email is None:
        return _unsub_html("الرابط غير صالح", "تعذّر التحقق من رابط إلغاء الاشتراك.", code=400)
    created = await CrmRepository(session).add_tag(
        subject_key=f"email:{email}", tag=Tag.UNSUBSCRIBED.value, lead_id=None, bitrix_lead_id=None,
        bitrix_deal_id=None, email=email, phone=None, matrix_row=None,
    )
    if created and settings.activecampaign_b2b_enabled:
        try:
            from app.modules.integrations.infrastructure.activecampaign.client import sync_b2b_contact

            await sync_b2b_contact(settings, email=email, full_name=None, phone=None,
                                   tags=[Tag.UNSUBSCRIBED.value], subscribe=False)
        except Exception:  # noqa: BLE001 - the unsubscribe itself is stored; AC is a mirror
            logger.warning("crm_unsubscribe_activecampaign_failed")
    logger.info("crm_unsubscribed", extra={"new": created})
    return _unsub_html("تم إلغاء الاشتراك", "ما بتوصلكم رسائل المتابعة والنصائح منا بعد الآن. "
                       "ومتى ما حبيتوا ترجعون، ردّوا على أي رسالة منا.")


# --------------------------------------------------------------------------- tracked clicks (marketing automation emails)


async def _record_click(settings: Settings, data: dict) -> None:
    from app.modules.sales.application.marketing_automations import MarketingAutomations
    from app.modules.sales.infrastructure.database import crm_session

    try:
        async with crm_session() as session:
            repo = CrmRepository(session)
            contact = await repo.get_marketing_contact(str(data.get("k") or ""))
            if contact:
                await MarketingAutomations(repo, settings).signals(
                    email=contact["email"], codes=[], daily=["email_click"], detail=str(data.get("t") or "")[:80]
                )
    except Exception:  # noqa: BLE001 - the redirect never depends on it
        logger.warning("crm_click_record_failed")


@router.get("/r", include_in_schema=False)
async def tracked_click(
    background: BackgroundTasks,
    t: str = Query(default="", max_length=2000),
    settings: Settings = Depends(get_settings),
):
    """Link in a marketing automation email: count the click (intent +15/day), then redirect."""
    from fastapi.responses import RedirectResponse

    from app.modules.sales.domain.unsubscribe import read_click_token

    secret = settings.crm_unsubscribe_secret
    data = read_click_token(secret, t) if secret else None
    if data is None:
        return RedirectResponse(settings.crm_booking_url or "https://business.sales.emasteryacademy.com/", status_code=302)
    background.add_task(_record_click, settings, data)
    return RedirectResponse(str(data["u"]), status_code=302, headers={"Cache-Control": "no-store"})
