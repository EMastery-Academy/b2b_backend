"""ActiveCampaign -> backend: sales signals from marketing automations become rep tasks.

AC automations (SALES-01 high intent, B2B-03 cold proposal, B2B-05 / ENG-02 re-engaged) end
with a "Webhook" action to ``POST /api/v1/crm/webhooks/activecampaign/{signal}?token=...``.
The backend finds our lead by the contact's email and gives the lead's rep a Bitrix task
(or a timeline comment when the endpoint has no task scope) on the deal, else the lead.

At most one task per signal, lead and day (crm.inbound_events dedupe key). Contacts that are
not Sales Academy leads are ignored.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.config import Settings
from app.modules.sales.domain.marketing import SALES_SIGNALS
from app.modules.sales.infrastructure.repositories import CrmRepository

logger = logging.getLogger("app.crm.marketing")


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


class SalesSignalService:
    def __init__(self, repo: CrmRepository, settings: Settings, perform=None) -> None:
        self._repo = repo
        self._settings = settings
        self._perform = perform  # activities._perform; injected by tests

    async def handle(self, signal: str, email: str, payload: dict[str, Any]) -> str:
        spec = SALES_SIGNALS[signal]
        lead = await self._repo.find_lead_by_email(email)
        if lead is None:
            return "unknown_contact"
        if lead.get("bitrix_deal_id"):
            entity, bitrix_id = "deal", int(lead["bitrix_deal_id"])
        elif lead.get("bitrix_lead_id"):
            entity, bitrix_id = "lead", int(lead["bitrix_lead_id"])
        else:
            return "not_in_bitrix"
        now = datetime.now(UTC)
        event_id = await self._repo.record_event(
            source="activecampaign",
            event_type=signal,
            entity_type=entity,
            entity_id=bitrix_id,
            dedupe_key=f"ac:{signal}:{lead['lead_id']}:{now:%Y-%m-%d}",
            payload={k: v for k, v in payload.items() if not str(k).startswith("token")},
        )
        if event_id is None:
            return "duplicate"
        perform = self._perform
        if perform is None:
            from app.modules.sales.workflows.activities import _perform as perform
        try:
            ref = await perform(
                {
                    "action": "task",
                    "entity": entity,
                    "bitrix_id": bitrix_id,
                    "lead_id": str(lead["lead_id"]),
                    "params": {
                        "title": spec.title,
                        "description": spec.description,
                        "deadline": (now + timedelta(hours=spec.due_hours)).isoformat(),
                    },
                },
                self._settings,
            )
        except Exception as exc:  # noqa: BLE001 - recorded on the event row for the admin view
            await self._repo.mark_event(event_id, "failed", str(exc)[:500])
            logger.warning("crm_ac_signal_failed", extra={"signal": signal, "error": str(exc)[:200]})
            return "failed"
        await self._repo.mark_event(event_id, "signalled")
        logger.info("crm_ac_signal", extra={"signal": signal, "entity": entity, "ref": str(ref)[:80]})
        return "task_created"


class KnownVisitorService:
    """Landing -> ActiveCampaign: a visitor who left an email before booking (stage 1, «زائر معروف»).

    No Bitrix lead: sales only hears about them through ActiveCampaign signals (score, pricing
    visits). A contact that is already one of our leads only gets the new ``beh:*`` tags, so a
    returning customer's stage, fields and source are never overwritten."""

    def __init__(self, repo: CrmRepository, settings: Settings, sync=None, automations=None) -> None:
        self._repo = repo
        self._settings = settings
        self._sync = sync  # activecampaign_client.sync_b2b_contact; injected by tests
        self._automations = automations  # MarketingAutomations; injected by tests

    async def handle(self, payload: dict[str, Any]) -> str:
        from app.modules.sales.application.marketing_automations import MarketingAutomations, automations_on
        from app.modules.sales.domain.marketing import MarketingEvent, STAGE_TAG_FOR_EVENT, event_data, event_tag
        from app.modules.sales.domain.segmentation import visitor_segment
        from app.modules.integrations.infrastructure.activecampaign.client import parse_tags as parse_ac_tags, sync_b2b_contact
        from app.modules.sales.workflows.activities import _test_recipient_allowed

        settings = self._settings
        email = str(payload.get("email") or "").strip()
        ac_on = bool(settings.activecampaign_b2b_enabled)
        if not ac_on and not automations_on(settings):
            return "disabled"
        if not email or not _test_recipient_allowed(settings, email):
            return "skipped"
        sync = self._sync or sync_b2b_contact
        automations = self._automations or MarketingAutomations(self._repo, settings)
        segment = visitor_segment(payload)
        behavior = [f"beh:{b}" for b in segment.behavior]
        page = str(payload.get("page") or "")
        daily = [PAGE_SIGNALS[page]] if page in PAGE_SIGNALS else []

        if payload.get("source") == "page":
            # A visitor we already know came back to a topic page: intent points (and A06) only.
            score = await automations.signals(email=email, codes=segment.behavior, daily=daily, detail=page or None)
            if score is None:
                return "page_unknown_contact"
            if ac_on and behavior:
                await sync(settings, email=email, tags=behavior)
            await automations.record(email=email, tags=behavior)
            return "page_scored"

        lead = await self._repo.find_lead_by_email(email)
        if lead is not None:
            if behavior and ac_on:
                await sync(settings, email=email, tags=behavior)
            await automations.record(email=email, tags=behavior, lead_id=str(lead["lead_id"]))
            await automations.signals(email=email, codes=segment.behavior, daily=daily, detail="visitor")
            return "known_lead_behavior" if behavior else "known_lead"
        event = MarketingEvent.VISITOR_KNOWN
        source = str(payload.get("source") or "hero")
        tags = [
            *parse_ac_tags(settings.activecampaign_b2b_base_tags),
            STAGE_TAG_FOR_EVENT[event],
            f"form:{source}",
            *segment.channel_tags(),
            *(["email:personal"] if segment.email_kind == "personal" else []),
            *behavior,
            event_tag(event),
        ]
        fields = {k: v for k, v in segment.fields().items() if k != "B2B_SEGMENT"}
        fields["B2B_SOURCE"] = f"visitor:{source}"
        if ac_on:
            await sync(
                settings,
                email=email,
                tags=tags,
                subscribe=True,
                fields=fields,
                event=event.value,
                event_data=event_data(source=source, channel=segment.channel, campaign=segment.utm.get("utm_campaign")),
            )
        await automations.record(email=email, tags=tags, event=event.value)
        await automations.signals(email=email, codes=segment.behavior, daily=daily, detail="visitor")
        return "visitor_synced"


# Landing topic pages -> daily intent signal (domain/intent.py).
PAGE_SIGNALS = {"/pricing": "visited_pricing", "/paths": "visited_paths", "/how": "visited_how", "/ai": "visited_ai"}
