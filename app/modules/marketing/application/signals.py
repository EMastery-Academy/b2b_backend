"""Marketing -> sales: a contact deserves a rep's attention.

Sources: ActiveCampaign automations (``POST /crm/webhooks/activecampaign/{signal}``: SALES-01
high intent, B2B-03 cold proposal, B2B-05 / ENG-02 re-engaged), the backend intent score
(high_intent at 50 points) and automation rows (A06 pricing_return, A08 onboarding handover).

Marketing only says *what* happened (``marketing.sales_signal``); sales decides whose task it is
and keeps it to one task per signal, lead and day (sales/application/signals.py).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from app.modules.marketing.domain.intent import email_key
from app.platform import events as platform_events

SALES_SIGNAL_EVENT = "marketing.sales_signal"
UNSUBSCRIBED_EVENT = "marketing.unsubscribed"


def contact_email(form: dict[str, Any]) -> str | None:
    """Email from an AC webhook body (form ``contact[email]``) or a JSON ``email``."""
    for key in ("contact[email]", "email"):
        value = form.get(key)
        if isinstance(value, str) and "@" in value:
            return value.strip()[:254]
    contact = form.get("contact")
    if isinstance(contact, dict) and isinstance(contact.get("email"), str) and "@" in contact["email"]:
        return contact["email"].strip()[:254]
    return None


async def publish_sales_signal(signal: str, email: str, payload: dict[str, Any], *, key: str | None = None) -> int:
    """Queue a sales signal. ``key`` makes a repeat a no-op (default: one per signal, contact and day)."""
    clean = {k: v for k, v in (payload or {}).items() if not str(k).startswith("token")}
    event_key = key or f"signal:{signal}:{email_key(email)}:{datetime.now(UTC):%Y-%m-%d}"
    return await platform_events.publish_now(
        platform_events.IntegrationEvent(SALES_SIGNAL_EVENT, event_key, {"signal": signal, "email": email, "payload": clean})
    )


async def publish_unsubscribed(email: str) -> int:
    return await platform_events.publish_now(
        platform_events.IntegrationEvent(UNSUBSCRIBED_EVENT, f"unsubscribed:{email_key(email)}", {"email": email})
    )
