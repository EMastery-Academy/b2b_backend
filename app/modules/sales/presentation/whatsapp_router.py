"""Editing WhatsApp message texts (``/admin/crm/whatsapp/messages``): application/whatsapp_editor.py."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from pydantic import BaseModel, Field
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import Settings, get_settings
from app.modules.identity import AdminUser, require_permissions
from app.modules.identity.domain.scopes import SALES_READ, SALES_WRITE
from app.modules.integrations.infrastructure.sendpulse.client import (
    SendPulseError,
    SendPulseNotConfigured,
    get_sendpulse_client,
)
from app.modules.sales.application.whatsapp_editor import EditorError, WhatsAppEditor
from app.modules.sales.domain.whatsapp_catalog import parse_custom, parse_links, parse_overrides
from app.modules.sales.infrastructure.database import get_crm_session
from app.modules.sales.infrastructure.whatsapp_versions import WhatsAppVersionRepository

logger = logging.getLogger("app.crm.whatsapp_editor")
router = APIRouter(prefix="/admin/crm/whatsapp/messages", tags=["Admin CRM WhatsApp"])
_read = require_permissions(SALES_READ, SALES_WRITE)
_write = require_permissions(SALES_WRITE)
KEY = Path(pattern=r"^[a-z][a-z0-9_]{2,59}$")


class TextIn(BaseModel):
    text: str = Field(min_length=1, max_length=1100, description="Variables by name: هلا {first_name} …")


def editor(session: AsyncSession, settings: Settings, *, client: object | None) -> WhatsAppEditor:
    return WhatsAppEditor(
        WhatsAppVersionRepository(session), client, overrides=parse_overrides(settings.crm_whatsapp_templates),
        custom=parse_custom(settings.crm_whatsapp_custom_templates), links=parse_links(settings.crm_content_links))


def _client(settings: Settings) -> object:
    try:
        return get_sendpulse_client(settings)
    except SendPulseNotConfigured as exc:
        raise HTTPException(503, {"code": "unavailable", "message": str(exc)}) from None


async def run(call):  # noqa: ANN001, ANN201
    try:
        return await call()
    except EditorError as exc:
        code = {"not_found": 404, "invalid": 422}.get(exc.code, 409)
        raise HTTPException(code, {"code": exc.code, "message": str(exc), "problems": exc.problems}) from None
    except SendPulseError as exc:
        raise HTTPException(502, {"code": "provider_error", "message": str(exc)}) from None


@router.get("")
async def list_messages(
    refresh: bool = Query(default=False, description="Read the approvals from SendPulse now, not the cache"),
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Every WhatsApp message: its texts (newest first, version 0 = built in), Meta's status of each, and
    ``sending_version``, the one customers get now (null = none is approved, so the message is skipped)."""
    problem = None
    try:
        return {"provider_error": None,
                "messages": await editor(session, settings, client=get_sendpulse_client(settings)).messages(refresh=refresh)}
    except (SendPulseNotConfigured, SendPulseError) as exc:
        problem = str(exc)  # the texts are still worth showing
    return {"provider_error": problem, "messages": await editor(session, settings, client=None).messages()}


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
