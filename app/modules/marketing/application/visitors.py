"""Landing -> marketing: known visitors and topic-page visits (stage 1, «زائر معروف»)."""

from __future__ import annotations

import logging
from typing import Any

from app.core.config import Settings
from app.modules.marketing.infrastructure.repositories import MarketingRepository

logger = logging.getLogger("app.marketing.visitors")


class KnownVisitorService:
    """Landing -> ActiveCampaign: a visitor who left an email before booking (stage 1, «زائر معروف»).

    No Bitrix lead: sales only hears about them through ActiveCampaign signals (score, pricing
    visits). A contact that is already one of our leads only gets the new ``beh:*`` tags, so a
    returning customer's stage, fields and source are never overwritten."""

    def __init__(self, repo: MarketingRepository, settings: Settings, sync=None, automations=None) -> None:
        self._repo = repo
        self._settings = settings
        self._sync = sync  # activecampaign_client.sync_b2b_contact; injected by tests
        self._automations = automations  # MarketingAutomations; injected by tests

    async def handle(self, payload: dict[str, Any]) -> str:
        from app.modules.integrations.infrastructure.activecampaign.client import parse_tags as parse_ac_tags, sync_b2b_contact
        from app.modules.marketing.application.automations import MarketingAutomations, automations_on
        from app.modules.marketing.domain.events import STAGE_TAG_FOR_EVENT, MarketingEvent, event_data, event_tag
        from app.modules.marketing.domain.intent import email_key
        from app.modules.marketing.domain.segmentation import visitor_segment
        from app.modules.messaging.application.b2b_email import recipient_allowed

        settings = self._settings
        email = str(payload.get("email") or "").strip()
        ac_on = bool(settings.activecampaign_b2b_enabled)
        if not ac_on and not automations_on(settings):
            return "disabled"
        if not email or not recipient_allowed(settings, email):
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

        # A lead's contact is linked by the sales.milestone events (marketing never reads sales tables).
        contact = await self._repo.get_marketing_contact(email_key(email))
        if contact is not None and contact.get("lead_id"):
            if behavior and ac_on:
                await sync(settings, email=email, tags=behavior)
            await automations.record(email=email, tags=behavior, lead_id=str(contact["lead_id"]))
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
