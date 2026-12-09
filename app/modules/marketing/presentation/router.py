"""Marketing endpoints on the CRM prefix (paths kept from the B2C backend for the cutover):
known visitors from the landing page, ActiveCampaign automation webhooks, the unsubscribe page
and tracked clicks in automation emails."""

from __future__ import annotations

import hmac
import logging

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Request, status
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import Settings, get_settings
from app.modules.integrations.infrastructure.registry import crm_ready
from app.modules.marketing.application import signals
from app.modules.marketing.application.automations import MarketingAutomations, automations_on
from app.modules.marketing.domain.events import SALES_SIGNAL_KEYS, Tag
from app.modules.marketing.domain.intent import email_key
from app.modules.marketing.domain.unsubscribe import read_click_token, read_token
from app.modules.marketing.infrastructure.database import get_marketing_session, marketing_session
from app.modules.marketing.infrastructure.repositories import MarketingRepository
from app.modules.marketing.presentation.schemas import VisitorIn, WebhookAck
from app.platform.http import parse_form_body, read_body, require_intake_key

logger = logging.getLogger("app.marketing.router")

router = APIRouter(prefix="/crm", tags=["Marketing"])


# --------------------------------------------------------------------------- known visitors


async def _handle_visitor(payload: dict, settings: Settings) -> None:
    from app.modules.marketing.application.visitors import KnownVisitorService

    try:
        async with marketing_session() as session:
            outcome = await KnownVisitorService(MarketingRepository(session), settings).handle(payload)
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
    require_intake_key(settings, x_intake_key)
    if not settings.crm_enabled or not (settings.activecampaign_b2b_enabled or automations_on(settings)):
        return WebhookAck(status="disabled")
    background.add_task(_handle_visitor, body.model_dump(mode="json", by_alias=True), settings)
    return WebhookAck(status="accepted")


# --------------------------------------------------------------------------- ActiveCampaign signals


@router.post(
    "/webhooks/activecampaign/{signal}",
    response_model=WebhookAck,
    status_code=status.HTTP_202_ACCEPTED,
    summary="ActiveCampaign automation webhook: a sales signal (high_intent, reengaged, proposal_inactive) "
    "becomes a task for the lead's rep in the CRM",
)
async def activecampaign_webhook(
    signal: str,
    request: Request,
    token: str | None = Query(default=None, max_length=200),
    settings: Settings = Depends(get_settings),
) -> WebhookAck:
    expected = settings.activecampaign_b2b_webhook_token or ""
    if not expected:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="ActiveCampaign webhook is not configured")
    if not token or not hmac.compare_digest(token.encode(), expected.encode()):
        logger.warning("crm_ac_webhook_rejected", extra={"signal": signal[:40]})
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
    if signal not in SALES_SIGNAL_KEYS:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown signal")
    body = await read_body(request, settings.crm_webhook_max_payload_bytes)
    payload = parse_form_body(body, request.headers.get("content-type", ""))
    email = signals.contact_email(payload)
    if not email:
        return WebhookAck(status="ignored")
    if not settings.crm_enabled or not crm_ready(settings):
        return WebhookAck(status="disabled")
    # Sales creates the task from the event (one per signal, lead and day).
    await signals.publish_sales_signal(signal, email, payload)
    return WebhookAck(status="accepted")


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
    session: AsyncSession = Depends(get_marketing_session),
    settings: Settings = Depends(get_settings),
):
    """The button on the page, or a mail client's RFC 8058 one-click request (List-Unsubscribe-Post).

    Stored on the marketing contact (the automations stop) and announced as
    ``marketing.unsubscribed`` (the sales journeys stop marketing emails and WhatsApp)."""
    email = _unsub_email(settings, t)
    if email is None:
        return _unsub_html("الرابط غير صالح", "تعذّر التحقق من رابط إلغاء الاشتراك.", code=400)
    repo = MarketingRepository(session)
    key = email_key(email)
    before = await repo.get_marketing_contact(key)
    created = Tag.UNSUBSCRIBED.value not in ((before or {}).get("tags") or [])
    await repo.upsert_marketing_contact(email_key=key, email=email, tags=[Tag.UNSUBSCRIBED.value])
    await signals.publish_unsubscribed(email)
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
    try:
        async with marketing_session() as session:
            repo = MarketingRepository(session)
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

    secret = settings.crm_unsubscribe_secret
    data = read_click_token(secret, t) if secret else None
    if data is None:
        return RedirectResponse(settings.crm_booking_url or "https://business.sales.emasteryacademy.com/", status_code=302)
    background.add_task(_record_click, settings, data)
    return RedirectResponse(str(data["u"]), status_code=302, headers={"Cache-Control": "no-store"})
