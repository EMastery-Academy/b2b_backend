"""WhatsApp messages (``/admin/crm/whatsapp/messages``): edit a text (application/whatsapp_editor.py),
write, submit and delete templates (application/whatsapp_templates.py)."""

from __future__ import annotations

import logging
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from pydantic import BaseModel, Field
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import Settings, get_settings
from app.modules.identity import AdminUser, get_audit_service, require_permissions
from app.modules.identity.application.services import AuditService
from app.modules.identity.domain.scopes import SALES_READ, SALES_WRITE
from app.modules.integrations.infrastructure.sendpulse.client import (
    SendPulseError,
    SendPulseNotConfigured,
    get_sendpulse_client,
)
from app.modules.sales.application.whatsapp_editor import EditorError, WhatsAppEditor
from app.modules.sales.application.whatsapp_templates import SettingStore, TemplateDesk, spec_of, template_variables
from app.modules.sales.application.whatsapp_usage import message_uses
from app.modules.sales.domain.whatsapp_catalog import parse_custom, parse_links, parse_overrides
from app.modules.sales.infrastructure.database import get_crm_session
from app.modules.sales.infrastructure.whatsapp_versions import WhatsAppVersionRepository
from app.platform.settings_router import get_runtime_settings_service
from app.platform.settings_store import RuntimeSettingsService, SettingsStoreError, SQLAppSettingsRepository

logger = logging.getLogger("app.crm.whatsapp_editor")
router = APIRouter(prefix="/admin/crm/whatsapp/messages", tags=["Admin CRM WhatsApp"])
_read = require_permissions(SALES_READ, SALES_WRITE)
_write = require_permissions(SALES_WRITE)
KEY = Path(pattern=r"^[a-z][a-z0-9_]{2,59}$")


class TextIn(BaseModel):
    text: str = Field(min_length=1, max_length=1100, description="Variables by name: هلا {first_name} …")


class ButtonIn(BaseModel):
    type: Literal["QUICK_REPLY", "URL"]
    text: str = Field(max_length=100)
    url: str | None = Field(default=None, max_length=2000)


class TemplateIn(BaseModel):
    """Lengths here only stop abuse; Meta's own limits are explained by the domain checks."""

    category: Literal["UTILITY", "MARKETING"]
    text: str = Field(min_length=1, max_length=1100, description="Variables by name: هلا {first_name} …")
    header: str | None = Field(default=None, max_length=200)
    footer: str | None = Field(default=None, max_length=200)
    buttons: list[ButtonIn] = Field(default_factory=list, max_length=20)

    def spec(self) -> dict[str, Any]:
        return spec_of(category=self.category, text=self.text, header=self.header, footer=self.footer,
                       buttons=[button.model_dump() for button in self.buttons])


class NewTemplateIn(TemplateIn):
    key: str = Field(pattern=r"^[a-z][a-z0-9_]{2,39}$", description="The template's name on WhatsApp")
    submit: bool = Field(default=False, description="Also send it to Meta for review")


class CheckIn(TemplateIn):
    key: str = Field(pattern=r"^[a-z][a-z0-9_]{2,59}$")
    new_text: bool = Field(default=False, description="A new text of an existing message: only `text` counts")


def editor(session: AsyncSession, settings: Settings, *, client: object | None, custom: dict | None = None,
           uses: dict | None = None) -> WhatsAppEditor:
    return WhatsAppEditor(
        WhatsAppVersionRepository(session), client, overrides=parse_overrides(settings.crm_whatsapp_templates),
        custom=parse_custom(settings.crm_whatsapp_custom_templates) if custom is None else custom,
        links=parse_links(settings.crm_content_links), uses=uses)


async def read_uses(session: AsyncSession, settings: Settings) -> dict | None:
    """None = unreadable: the texts still show, and nothing can be deleted."""
    try:
        return await message_uses(session, settings)
    except Exception:  # noqa: BLE001
        logger.exception("crm_whatsapp_uses_unreadable")
        return None


async def desk(session: AsyncSession, settings: Settings, service: RuntimeSettingsService, admin: AdminUser) -> TemplateDesk:
    if not settings.settings_runtime_enabled:
        raise HTTPException(503, {"code": "unavailable", "message": "Runtime settings are switched off"})
    client, uses = _client(settings), await read_uses(session, settings)
    return TemplateDesk(
        lambda custom: editor(session, settings, client=client, custom=custom, uses=uses),
        WhatsAppVersionRepository(session), client,
        SettingStore(service, SQLAppSettingsRepository(), fallback=settings.crm_whatsapp_custom_templates, actor=admin),
        links=parse_links(settings.crm_content_links), actor=getattr(admin, "email", None))


def _client(settings: Settings) -> object:
    try:
        return get_sendpulse_client(settings)
    except SendPulseNotConfigured as exc:
        raise HTTPException(503, {"code": "unavailable", "message": str(exc)}) from None


async def run(call):  # noqa: ANN001, ANN201
    try:
        return await call()
    except EditorError as exc:
        code = {"not_found": 404, "invalid": 422, "not_ours": 403, "unavailable": 503}.get(exc.code, 409)
        raise HTTPException(code, {"code": exc.code, "message": str(exc), "problems": exc.problems}) from None
    except SendPulseError as exc:
        raise HTTPException(502, {"code": "provider_error", "message": str(exc)}) from None
    except SettingsStoreError as exc:
        raise HTTPException(503, {"code": "unavailable", "message": str(exc)}) from None


@router.get("")
async def list_messages(
    refresh: bool = Query(default=False, description="Read the approvals from SendPulse now, not the cache"),
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Every WhatsApp message: its texts (newest first, version 0 = built in), Meta's status of each, and
    ``sending_version``, the one customers get now (null = none is approved, so the message is skipped)."""
    uses = await read_uses(session, settings)
    variables = template_variables(parse_links(settings.crm_content_links))
    try:
        full = editor(session, settings, client=get_sendpulse_client(settings), uses=uses)
        return {"provider_error": None, "messages": await full.messages(refresh=refresh),
                "other_templates": await full.other_templates(), "template_variables": variables}
    except (SendPulseNotConfigured, SendPulseError) as exc:
        problem = str(exc)  # the texts are still worth showing
    return {"provider_error": problem, "messages": await editor(session, settings, client=None, uses=uses).messages(),
            "other_templates": [], "template_variables": variables}


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_template(
    body: NewTemplateIn,
    admin: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
    service: RuntimeSettingsService = Depends(get_runtime_settings_service),
    audit: AuditService = Depends(get_audit_service),
) -> dict:
    """Write a new template, and send it for review with ``submit``. When SendPulse refuses it the draft
    is kept and ``submit_error`` says why."""
    templates, spec = await desk(session, settings, service, admin), body.spec()
    out = await run(lambda: templates.create(body.key, spec))
    await audit.record(actor=admin, action="whatsapp.template_created", entity_type="whatsapp_template",
                       entity_id=body.key, after=spec)
    if not body.submit:
        return {**out, "submit_error": None}
    try:
        out = await templates.submit(body.key)
    except (EditorError, SendPulseError) as exc:
        return {**out, "submit_error": str(exc)}
    await audit.record(actor=admin, action="whatsapp.template_submitted", entity_type="whatsapp_template",
                       entity_id=body.key)
    return {**out, "submit_error": None}


@router.post("/check")
async def check_template_text(
    body: CheckIn,
    admin: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
    service: RuntimeSettingsService = Depends(get_runtime_settings_service),
) -> dict:
    """Compare a text with the approved templates on the number and Meta's rules. Sends and saves nothing.
    ``problems`` stop a submission; ``warnings`` are risks to confirm: a rejection emails the managers."""
    if body.new_text:
        return await run(lambda: editor(session, settings, client=_client(settings)).review(body.key, body.text))
    templates = await desk(session, settings, service, admin)
    return await run(lambda: templates.review(body.key, body.spec()))


@router.put("/{key}/draft")
async def update_draft(
    body: TemplateIn,
    key: str = KEY,
    admin: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
    service: RuntimeSettingsService = Depends(get_runtime_settings_service),
    audit: AuditService = Depends(get_audit_service),
) -> dict:
    """Change a template that was not sent for review yet (409 once it was)."""
    templates, spec = await desk(session, settings, service, admin), body.spec()
    out = await run(lambda: templates.update_draft(key, spec))
    await audit.record(actor=admin, action="whatsapp.template_updated", entity_type="whatsapp_template",
                       entity_id=key, after=spec)
    return out


@router.post("/{key}/submit")
async def submit_template(
    key: str = KEY,
    admin: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
    service: RuntimeSettingsService = Depends(get_runtime_settings_service),
    audit: AuditService = Depends(get_audit_service),
) -> dict:
    """Send one draft to Meta for review (minutes to 24 hours)."""
    templates = await desk(session, settings, service, admin)
    out = await run(lambda: templates.submit(key))
    await audit.record(actor=admin, action="whatsapp.template_submitted", entity_type="whatsapp_template", entity_id=key)
    return out


@router.delete("/{key}/versions/{version}")
async def delete_version(
    key: str = KEY,
    version: int = Path(ge=0),
    admin: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
    service: RuntimeSettingsService = Depends(get_runtime_settings_service),
    audit: AuditService = Depends(get_audit_service),
) -> dict:
    """Delete one text's template from WhatsApp (0 = the original). 409 when customers would stop
    getting the message. It cannot be undone, and the name cannot be used again."""
    templates = await desk(session, settings, service, admin)
    out = await run(lambda: templates.delete_version(key, version))
    await audit.record(actor=admin, action="whatsapp.template_deleted", entity_type="whatsapp_template",
                       entity_id=key, after={"version": version})
    return out


@router.delete("/{key}")
async def delete_message(
    key: str = KEY,
    admin: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
    service: RuntimeSettingsService = Depends(get_runtime_settings_service),
    audit: AuditService = Depends(get_audit_service),
) -> dict:
    """Remove a template written here with every text of it. 409 while a journey or a flow uses it."""
    templates = await desk(session, settings, service, admin)
    names = await run(lambda: templates.delete_message(key))
    await audit.record(actor=admin, action="whatsapp.template_removed", entity_type="whatsapp_template",
                       entity_id=key, after={"templates": names})
    return {"key": key, "deleted_templates": names}


@router.post("/{key}/versions", status_code=status.HTTP_201_CREATED)
async def save_message(
    body: TextIn,
    key: str = KEY,
    admin: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Save a new text and submit it to Meta. Customers get it once approved (minutes to 24 hours)."""
    out = await run(lambda: editor(session, settings, client=_client(settings)).save(
        key, body.text, actor=getattr(admin, "email", None)))
    logger.info("crm_whatsapp_text_saved", extra={"message_key": key, "version": out["versions"][0]["version"]})
    return out


@router.post("/{key}/versions/{version}/restore", status_code=status.HTTP_201_CREATED)
async def restore_message(
    key: str = KEY,
    version: int = Path(ge=0),
    admin: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Make an older text the current one again (0 = the built-in text). No new approval is needed."""
    return await run(lambda: editor(session, settings, client=_client(settings)).restore(
        key, version, actor=getattr(admin, "email", None)))
