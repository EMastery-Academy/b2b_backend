"""``MarketingPlatform`` over ActiveCampaign (contacts, tags, list, Event Tracking)."""

from __future__ import annotations

import hmac
import logging
from collections.abc import Sequence

from app.modules.integrations.domain.conventions import split_full_name
from app.modules.integrations.domain.models import MarketingContact, MarketingSyncResult
from app.modules.integrations.infrastructure.activecampaign.client import ActiveCampaignClient, ActiveCampaignError

logger = logging.getLogger("app.integrations.activecampaign")


class ActiveCampaignPlatform:
    """``fields`` keys of :class:`MarketingContact` are AC perstags (unknown ones are skipped)."""

    name = "activecampaign"

    def __init__(
        self,
        client: ActiveCampaignClient,
        *,
        list_id: str | None = None,
        account_id: str | None = None,
        event_key: str | None = None,
        webhook_token: str | None = None,
    ) -> None:
        self._client = client
        self._list_id = list_id
        self._account_id = account_id
        self._event_key = event_key
        self._webhook_token = webhook_token or ""

    async def sync_contact(
        self,
        contact: MarketingContact,
        *,
        tags: Sequence[str] = (),
        subscribe: bool = False,
        event: str | None = None,
        event_data: str = "",
    ) -> MarketingSyncResult:
        first, last = split_full_name(contact.full_name or "")
        contact_id = await self._client.sync_contact(
            contact.email, first_name=first, last_name=last, phone=contact.phone, fields=dict(contact.fields) or None
        )
        applied = await self._client.add_tags(contact_id, list(tags)) if tags else []
        if subscribe and self._list_id:
            await self._client.subscribe(contact_id, str(self._list_id))
        sent = event if event and await self.track_event(contact.email, event, event_data) else None
        return MarketingSyncResult(contact_id=contact_id, tags_applied=len(applied), event_sent=sent)

    async def add_tags(self, email: str, tags: Sequence[str]) -> int:
        contact_id = await self._client.sync_contact(email)
        return len(await self._client.add_tags(contact_id, list(tags)))

    async def track_event(self, email: str, event: str, data: str = "") -> bool:
        """Best effort: False when Event Tracking is not configured or AC refuses the event."""
        if not (self._account_id and self._event_key):
            return False
        try:
            await self._client.track_event(
                account_id=self._account_id, event_key=self._event_key, email=email, event=event, data=data
            )
        except ActiveCampaignError as exc:
            logger.warning("activecampaign_event_failed", extra={"event": event, "error": str(exc)[:200]})
            return False
        return True

    def verify_webhook(self, token: str | None) -> bool:
        return bool(self._webhook_token) and hmac.compare_digest((token or "").encode(), self._webhook_token.encode())
