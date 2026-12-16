"""B2B customer email, shared by sales (journeys, webinar) and marketing (automations).

Renders a keyed email (``infrastructure/b2b_emails.py``) and sends it through SendPulse SMTP,
falling back to the central Resend sender when SendPulse refuses before sending (401/403,
sender not configured). A SendPulse error after the request left (timeout, 5xx) is never
retried or failed over: the email may have gone out.

Callers turn the exceptions into their own step outcomes:
``EmailSkipped`` (deliberately not sent), ``EmailNotSent`` (failed, do not retry).
"""

from __future__ import annotations

import json
import logging
import re

from app.core.booking_links import BLOCKED_REASON, contains_booking_link
from app.core.config import Settings
from app.modules.integrations.domain.conventions import same_phone
from app.modules.messaging.infrastructure.b2b_emails import SalesEmailContext, build_sales_email

logger = logging.getLogger("app.messaging.b2b_email")


class EmailSkipped(Exception):
    """Not sent on purpose: notifications off, provider not configured, test-recipient filter."""


class EmailNotSent(Exception):
    """The provider failed after the request may have left: record it, never retry."""


class ProviderUnavailable(Exception):
    """The provider refused the request without sending: safe to use the next one."""


def is_production(settings: Settings) -> bool:
    return settings.environment.lower() in {"production", "prod"}


def recipient_allowed(settings: Settings, value: str | None) -> bool:
    """Outside production, customer messages go only to CRM_TEST_RECIPIENTS (emails or phones)."""
    if is_production(settings):
        return True
    if not value:
        return False
    allowed = [item.strip().lower() for item in (settings.crm_test_recipients or "").split(",") if item.strip()]
    if "@" in value:
        return value.strip().lower() in allowed
    return any(same_phone(item, value) for item in allowed if "@" not in item)


def digits(value: str | None) -> str:
    return re.sub(r"\D", "", value or "")


def video_links(settings: Settings) -> dict[str, str]:
    """CRM_VIDEO_LINKS: {slot: https URL}; anything else is dropped."""
    try:
        raw = json.loads(settings.crm_video_links or "{}")
    except ValueError:
        logger.warning("crm_video_links_invalid_json")
        return {}
    return {str(k): str(v) for k, v in raw.items() if str(v).startswith("https://")} if isinstance(raw, dict) else {}


def content_links(settings: Settings) -> dict[str, str]:
    """CRM_CONTENT_LINKS: {name: http(s) URL} for ``{links.name}`` in emails; anything else is dropped."""
    try:
        raw = json.loads(getattr(settings, "crm_content_links", None) or "{}")
    except ValueError:
        logger.warning("crm_content_links_invalid_json")
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items() if str(v).startswith(("http://", "https://"))}


async def published_documents(keys: list[str]) -> dict[str, dict]:
    """Published email-studio documents for ``keys``; empty when the lookup fails (a studio outage
    must not stop customer emails: the code builder / marketing copy is used instead)."""
    from app.modules.messaging.infrastructure.database import messaging_session
    from app.modules.messaging.infrastructure.email_document_repository import EmailDocumentRepository

    try:
        async with messaging_session() as session:
            return await EmailDocumentRepository(session).published(keys)
    except Exception as exc:  # noqa: BLE001
        logger.warning("crm_email_document_lookup_failed", extra={"keys": keys[:5], "error": str(exc)[:200]})
        return {}


async def build(settings: Settings, key: str, *, to_email: str, ctx: SalesEmailContext):
    """The key's published email-studio document when there is one, else its code builder."""
    document = (await published_documents([key])).get(key)
    email = build_sales_email(settings, key, to_email=to_email, ctx=ctx, document=document)
    if contains_booking_link(email.html) or contains_booking_link(email.text):
        logger.error("crm_email_booking_link_blocked", extra={"template": key})
        raise EmailSkipped(BLOCKED_REASON)
    return email


async def send_via_resend(settings: Settings, to_email: str, key: str, ctx: SalesEmailContext) -> str:
    """The central sender (notifications@). Returns the provider message id."""
    from app.modules.messaging.application.services import NotificationService
    from app.modules.messaging.infrastructure.resend_adapter import ResendEmailSender

    if not settings.notifications_enabled:
        raise EmailSkipped("notifications_disabled")
    email = await build(settings, key, to_email=to_email, ctx=ctx)
    return await NotificationService(ResendEmailSender(settings)).send(email)


async def send_via_sendpulse(settings: Settings, to_email: str, key: str, ctx: SalesEmailContext) -> str:
    """SendPulse SMTP API (never retried: a timeout may have sent it). Returns ``sendpulse-email:<id>``."""
    from app.modules.integrations.infrastructure.sendpulse.client import (
        SendPulseError,
        SendPulseNotConfigured,
        get_sendpulse_client,
    )

    if not settings.crm_email_from:
        raise ProviderUnavailable("CRM_EMAIL_FROM (a SendPulse sender) is not configured")
    email = await build(settings, key, to_email=to_email, ctx=ctx)
    try:
        client = get_sendpulse_client(settings)
    except SendPulseNotConfigured as exc:
        raise EmailSkipped("sendpulse_not_configured") from exc
    try:
        message_id = await client.send_email(
            to_email=to_email,
            to_name=ctx.recipient_name,
            from_email=email.from_email,
            from_name=email.from_name,
            subject=email.subject,
            html=email.html,
            text=email.text,
            reply_to=email.reply_to,
        )
    except SendPulseError as exc:
        if exc.code in {"HTTP_401", "HTTP_403"}:
            # Refused before sending (e.g. SMTP not activated on the account): safe to fall back.
            raise ProviderUnavailable(f"sendpulse {exc.code}: {str(exc)[-120:]}") from None
        raise EmailNotSent(f"Email not sent: {exc}") from None
    return f"sendpulse-email:{message_id}"


async def send_b2b_email(settings: Settings, to_email: str, key: str, ctx: SalesEmailContext) -> str:
    """CRM_EMAIL_PROVIDER (sendpulse, falling back to resend) or resend. Returns a reference."""
    if (settings.crm_email_provider or "sendpulse").strip().lower() == "sendpulse":
        try:
            return await send_via_sendpulse(settings, to_email, key, ctx)
        except ProviderUnavailable as exc:
            return f"resend:{await send_via_resend(settings, to_email, key, ctx)} (fallback: {exc})"
    return f"resend:{await send_via_resend(settings, to_email, key, ctx)}"


__all__ = [
    "EmailNotSent",
    "build",
    "content_links",
    "published_documents",
    "EmailSkipped",
    "ProviderUnavailable",
    "SalesEmailContext",
    "digits",
    "is_production",
    "recipient_allowed",
    "send_b2b_email",
    "send_via_resend",
    "send_via_sendpulse",
    "video_links",
]
