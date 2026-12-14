"""ActiveCampaign tools: readiness, one contact (tags + automations), lists and automations, and the few
hand writes (sync a contact with tags, send an Event Tracking event, add a contact to an automation).

Our ``crm.leads`` / ``crm.lead_tags`` stay the source of truth; nothing here edits or deletes an
automation. Adding a contact to an automation starts real emails, so it is dry run → confirm.
"""

from __future__ import annotations

from typing import Any

from pydantic import Field

from app.ai.toolkit.base import Input, Risk, ToolContext, ToolError, tool
from app.ai.toolkit.emails import fingerprint, guarded
from app.core.config import get_settings
from app.modules.identity.domain.scopes import INTEGRATIONS_READ, MARKETING_READ, MARKETING_WRITE

AC_READ = (INTEGRATIONS_READ, MARKETING_READ, MARKETING_WRITE)
AC_WRITE = (MARKETING_WRITE,)
EMAIL = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"


def admin() -> Any:
    """The ActiveCampaign admin service (tests swap this for one over a fake client)."""
    from app.modules.marketing.application.activecampaign_admin import ActiveCampaignAdmin

    return ActiveCampaignAdmin(get_settings())


class NoInput(Input):
    pass


@tool("activecampaign.status", title="ActiveCampaign status", scopes=AC_READ)
async def status(ctx: ToolContext, data: NoInput) -> dict[str, Any]:
    """Is ActiveCampaign ready for the B2B automations: API reachable, custom fields, event tracking,
    the B2B list and the automation switches."""
    from app.modules.marketing.presentation.admin_router import activecampaign_status

    return await guarded(activecampaign_status(_=ctx.user, settings=get_settings()))


class ContactIn(Input):
    email: str = Field(pattern=EMAIL, max_length=254)


@tool("activecampaign.contact", title="ActiveCampaign contact", scopes=AC_READ)
async def contact(ctx: ToolContext, data: ContactIn) -> dict[str, Any]:
    """One contact by email: id, name, its tags and the automations it is in (with status)."""
    return await guarded(admin().contact(data.email))


@tool("activecampaign.lists", title="ActiveCampaign lists", scopes=AC_READ)
async def lists(ctx: ToolContext, data: NoInput) -> dict[str, Any]:
    """The account's lists (id, name)."""
    return {"items": await guarded(admin().lists())}


@tool("activecampaign.automations", title="ActiveCampaign automations", scopes=AC_READ)
async def automations(ctx: ToolContext, data: NoInput) -> dict[str, Any]:
    """The account's automations (id, name, status, entered / exited counts)."""
    return {"items": await guarded(admin().automations())}


class SyncIn(Input):
    email: str = Field(pattern=EMAIL, max_length=254)
    full_name: str | None = Field(default=None, max_length=200)
    phone: str | None = Field(default=None, max_length=40)
    tags: list[str] = Field(default_factory=list, max_length=20, description="Tags to add (never removes)")


@tool("activecampaign.sync_contact", title="Sync a contact to ActiveCampaign", scopes=AC_WRITE, risk=Risk.WRITE)
async def sync_contact(ctx: ToolContext, data: SyncIn) -> dict[str, Any]:
    """Create or update the contact and add tags. Tags can start AC automations that listen for them."""
    result = await guarded(admin().sync_contact(data.email, full_name=data.full_name, phone=data.phone,
                                                tags=data.tags))
    ctx.record("activecampaign.contact_synced", "activecampaign_contact", result["contact_id"], None,
               {"tags": data.tags})
    return result


class EventIn(Input):
    email: str = Field(pattern=EMAIL, max_length=254)
    event: str = Field(min_length=1, max_length=80, description="Event name (e.g. b2b_meeting_booked)")
    data: str = Field(default="", max_length=500)


@tool("activecampaign.track_event", title="Send an ActiveCampaign event", scopes=AC_WRITE, risk=Risk.WRITE,
      idempotent=False)
async def track_event(ctx: ToolContext, data: EventIn) -> dict[str, Any]:
    """Send one Event Tracking event for a contact (automations can start on it)."""
    result = await guarded(admin().track_event(data.email, data.event, data.data))
    ctx.record("activecampaign.event_tracked", "activecampaign_event", data.event, None, {"email": data.email})
    return result


class AutomationIn(Input):
    email: str = Field(pattern=EMAIL, max_length=254)
    automation_id: str = Field(pattern=r"^[0-9]{1,12}$")
    dry_run: bool = True
    confirm_token: str | None = None


@tool("activecampaign.add_to_automation", title="Add a contact to an ActiveCampaign automation",
      scopes=AC_WRITE, risk=Risk.WRITE, idempotent=False)
async def add_to_automation(ctx: ToolContext, data: AutomationIn) -> dict[str, Any]:
    """Put a contact into an automation (it starts sending to them). Two steps: dry_run=true shows the
    contact, the automation and whether the contact is already in it; then dry_run=false with the token."""
    service = admin()
    found = await guarded(service.contact(data.email))
    known = {str(a.get("id")): a for a in await guarded(service.automations())}
    automation = known.get(data.automation_id)
    if automation is None:
        raise ToolError("not_found", "No ActiveCampaign automation with this id (activecampaign.automations)")
    already = [a for a in found.get("automations", []) if str(a.get("automation_id")) == data.automation_id]
    target = f"{data.email.strip().lower()}:{data.automation_id}"
    revision = fingerprint(found.get("contact", {}).get("id"), len(already))
    if data.dry_run:
        return {"dry_run": True, "contact": found.get("contact"), "automation": automation,
                "already_in_automation": already, "confirm_token": ctx.confirm_token(target, revision)}
    ctx.check_confirm(data.confirm_token, target, revision)
    result = await guarded(service.add_to_automation(data.email, data.automation_id))
    ctx.record("activecampaign.contact_added_to_automation", "activecampaign_contact", result["contact_id"], None,
               {"automation_id": data.automation_id, "contact_automation_id": result.get("contact_automation_id")})
    return {"dry_run": False, **result}
