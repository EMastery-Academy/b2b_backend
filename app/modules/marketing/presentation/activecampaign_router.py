"""ActiveCampaign reads and hand-made writes for the dashboard (``application/activecampaign_admin.py``).

- ``GET  /admin/crm/activecampaign/contacts?email=``            one contact, its tags and automations
- ``GET  /admin/crm/activecampaign/lists``                      the account's lists
- ``GET  /admin/crm/activecampaign/automations``                the account's automations
- ``POST /admin/crm/activecampaign/automations/{id}/contacts``  add one contact to an automation
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query
from pydantic import BaseModel, Field

from app.core.config import Settings, get_settings
from app.modules.identity import AdminUser, require_permissions
from app.modules.identity.application.services import AuditService
from app.modules.identity.domain.scopes import INTEGRATIONS_READ, MARKETING_READ, MARKETING_WRITE
from app.modules.identity.presentation.dependencies import get_audit_service
from app.modules.marketing.application.activecampaign_admin import ActiveCampaignAdmin

router = APIRouter(prefix="/admin/crm/activecampaign", tags=["Admin ActiveCampaign"])

_read = require_permissions(INTEGRATIONS_READ, MARKETING_READ, MARKETING_WRITE)
_write = require_permissions(MARKETING_WRITE)


class AutomationContactIn(BaseModel):
    email: str = Field(max_length=254)


@router.get("/contacts")
async def activecampaign_contact(
    email: Annotated[str, Query(max_length=254)],
    _: AdminUser = Depends(_read),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return await ActiveCampaignAdmin(settings).contact(email)


@router.get("/lists")
async def activecampaign_lists(_: AdminUser = Depends(_read), settings: Settings = Depends(get_settings)) -> dict:
    return {"items": await ActiveCampaignAdmin(settings).lists()}


@router.get("/automations")
async def activecampaign_automations(_: AdminUser = Depends(_read), settings: Settings = Depends(get_settings)) -> dict:
    return {"items": await ActiveCampaignAdmin(settings).automations()}


@router.post("/automations/{automation_id}/contacts")
async def activecampaign_add_to_automation(
    automation_id: Annotated[str, Path(pattern=r"^[0-9]{1,12}$")],
    body: AutomationContactIn,
    admin: AdminUser = Depends(_write),
    settings: Settings = Depends(get_settings),
    audit: AuditService = Depends(get_audit_service),
) -> dict[str, Any]:
    result = await ActiveCampaignAdmin(settings).add_to_automation(body.email, automation_id)
    await audit.record(actor=admin, action="activecampaign.contact_added_to_automation", entity_type="ac_automation",
                       entity_id=automation_id, after={"contact_id": result["contact_id"]})
    return result
