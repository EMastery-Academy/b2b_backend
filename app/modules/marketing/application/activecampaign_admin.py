"""ActiveCampaign as the admin dashboard and the AI tools see it: one contact (tags, automations), the
account's lists and automations, and the few writes the team does by hand (sync a contact with tags,
add it to an automation, send an Event Tracking event).

Our ``crm.leads`` / ``crm.lead_tags`` stay the source of truth; nothing here deletes or edits an
automation. The API key never leaves the client.
"""

from __future__ import annotations

from typing import Any

from app.core.config import Settings
from app.core.errors import IntegrationUnavailableError, NotFoundError, ValidationError


def _client(settings: Settings, client: Any = None) -> Any:
    if client is not None:
        return client
    from app.modules.integrations.infrastructure.activecampaign.client import (
        ActiveCampaignNotConfigured,
        get_activecampaign_client,
    )

    try:
        return get_activecampaign_client(settings)
    except ActiveCampaignNotConfigured as exc:
        raise IntegrationUnavailableError(str(exc)) from exc


def _email(value: str | None) -> str:
    email = (value or "").strip().lower()
    if "@" not in email or len(email) > 254:
        raise ValidationError("A valid email address is required")
    return email


class ActiveCampaignAdmin:
    def __init__(self, settings: Settings, *, client: Any = None) -> None:
        self.settings = settings
        self._client_override = client

    @property
    def client(self) -> Any:
        return _client(self.settings, self._client_override)

    async def _call(self, coro: Any) -> Any:
        from app.modules.integrations.infrastructure.activecampaign.client import ActiveCampaignError

        try:
            return await coro
        except ActiveCampaignError as exc:
            raise IntegrationUnavailableError(str(exc)) from exc

    async def contact(self, email: str) -> dict[str, Any]:
        """One contact by email with its tags and automations (automation names resolved)."""
        client = self.client
        email = _email(email)
        found = await self._call(client.get_contact(email))
        if found is None:
            raise NotFoundError("No ActiveCampaign contact with this email")
        contact_id = str(found["id"])
        tags = await self._call(client.contact_tags(contact_id))
        runs = await self._call(client.contact_automations(contact_id))
        names = {a["id"]: a["name"] for a in await self._call(client.automations())} if runs else {}
        return {
            "contact": found,
            "tags": tags,
            "automations": [{**run, "name": names.get(run["automation_id"])} for run in runs],
        }

    async def lists(self) -> list[dict[str, Any]]:
        return await self._call(self.client.lists())

    async def automations(self) -> list[dict[str, Any]]:
        return await self._call(self.client.automations())

    async def add_to_automation(self, email: str, automation_id: str) -> dict[str, Any]:
        client = self.client
        email = _email(email)
        if not str(automation_id).isdigit():
            raise ValidationError("automation_id is the ActiveCampaign automation number")
        found = await self._call(client.get_contact(email))
        if found is None:
            raise NotFoundError("No ActiveCampaign contact with this email; sync it first")
        known = {a["id"]: a for a in await self._call(client.automations())}
        if str(automation_id) not in known:
            raise NotFoundError("No ActiveCampaign automation with this id")
        ref = await self._call(client.add_to_automation(str(found["id"]), str(automation_id)))
        return {"contact_id": str(found["id"]), "automation": known[str(automation_id)], "contact_automation_id": ref}

    async def sync_contact(self, email: str, *, full_name: str | None = None, phone: str | None = None,
                           tags: list[str] | None = None) -> dict[str, Any]:
        client = self.client
        email = _email(email)
        from app.modules.integrations.domain.conventions import split_full_name

        first, last = split_full_name(full_name or "")
        contact_id = await self._call(client.sync_contact(email, first_name=first, last_name=last, phone=phone))
        applied = await self._call(client.add_tags(contact_id, list(tags or []))) if tags else []
        return {"contact_id": str(contact_id), "tags_applied": applied}

    async def track_event(self, email: str, event: str, data: str = "") -> dict[str, Any]:
        email = _email(email)
        account_id = self.settings.activecampaign_b2b_account_id
        event_key = self.settings.activecampaign_b2b_event_key
        if not (account_id and event_key):
            raise IntegrationUnavailableError("ActiveCampaign Event Tracking is not configured")
        if not event or len(event) > 80:
            raise ValidationError("event is 1-80 characters")
        await self._call(self.client.track_event(account_id=account_id, event_key=event_key, email=email,
                                                 event=event, data=data[:500]))
        return {"event": event, "sent": True}


__all__ = ["ActiveCampaignAdmin"]
