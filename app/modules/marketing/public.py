"""What other modules may import from marketing.

Sales uses the lead's segment for routing (senior reps, first-contact deadlines, the brief on the
CRM timeline), builds tracked / unsubscribe links into its journey emails and checks who owns the
marketing emails. Its nurture emails count against marketing's "one email per contact per day"
(``last_marketing_email_at`` / ``mark_marketing_email``, the only I/O here). Everything else between the two modules goes through outbox events:
``sales.milestone`` / ``sales.form_submitted`` in, ``marketing.sales_signal`` /
``marketing.unsubscribed`` out. ``tests/unit/test_module_boundaries.py`` enforces it.
"""

from __future__ import annotations

from datetime import datetime, timezone

from app.modules.marketing.domain.events import MARKETING_EMAILS, marketing_owned_by_activecampaign
from app.modules.marketing.domain.segmentation import LeadSegment, clean_behavior, lead_segment, with_utm
from app.modules.marketing.domain.unsubscribe import click_url, unsubscribe_url


async def last_marketing_email_at(email: str | None) -> datetime | None:
    """When this contact last got a capped marketing email (None: never, or not a marketing contact)."""
    from app.modules.marketing.domain.intent import email_key
    from app.modules.marketing.infrastructure.database import marketing_session
    from app.modules.marketing.infrastructure.repositories import MarketingRepository

    if not email:
        return None
    async with marketing_session() as session:
        contact = await MarketingRepository(session).get_marketing_contact(email_key(email))
    last = (contact or {}).get("last_marketing_email_at")
    return last.replace(tzinfo=timezone.utc) if last is not None and last.tzinfo is None else last


async def mark_marketing_email(email: str | None) -> None:
    """Count an email sent now against the contact's daily limit."""
    from app.modules.marketing.domain.intent import email_key
    from app.modules.marketing.infrastructure.database import marketing_session
    from app.modules.marketing.infrastructure.repositories import MarketingRepository

    if email:
        async with marketing_session() as session:
            await MarketingRepository(session).mark_marketing_email(email_key(email), datetime.now(timezone.utc))


async def flow_whatsapp_uses() -> list[dict[str, str]]:
    """Every WhatsApp message a custom flow sends: ``[{"template", "flow_id", "name"}]``. Counts drafts, live
    versions and older versions some contact is still running."""
    from app.modules.marketing.infrastructure.database import marketing_session
    from app.modules.marketing.infrastructure.flow_repository import FlowRepository

    async with marketing_session() as session:
        rows = await FlowRepository(session).graphs_in_use()
    found = {(str((node.get("props") or {}).get("template")), row["flow_id"]): row["name"]
             for row in rows for node in row["graph"].get("nodes") or [] if node.get("type") == "whatsapp"}
    return [{"template": template, "flow_id": flow_id, "name": name} for (template, flow_id), name in found.items()]


__all__ = [
    "MARKETING_EMAILS",
    "LeadSegment",
    "last_marketing_email_at",
    "mark_marketing_email",
    "flow_whatsapp_uses",
    "clean_behavior",
    "click_url",
    "lead_segment",
    "marketing_owned_by_activecampaign",
    "unsubscribe_url",
    "with_utm",
]
