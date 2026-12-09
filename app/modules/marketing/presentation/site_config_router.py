"""B2B landing runtime config: admin edit (dashboard → Site) and the public read the landing uses.

Same paths as the B2C backend (``crm``); keep them in step (dashboard ``npm run api:parity``).
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlmodel.ext.asyncio.session import AsyncSession

from app.modules.identity import AdminUser, require_permissions
from app.modules.identity.domain.scopes import MARKETING_READ, MARKETING_WRITE
from app.modules.marketing.domain import site_config as site
from app.modules.marketing.infrastructure.database import get_marketing_session
from app.modules.marketing.infrastructure.site_config_repository import SiteConfigConflict, SiteConfigRepository

logger = logging.getLogger(__name__)

admin_router = APIRouter(prefix="/admin/crm/site-config", tags=["Admin CRM site config"])
public_router = APIRouter(prefix="/b2b", tags=["B2B landing"])

_read = require_permissions(MARKETING_READ, MARKETING_WRITE)
_write = require_permissions(MARKETING_WRITE)


class SectionInfo(BaseModel):
    key: str
    label: str
    default_visible: bool


class SiteConfigOut(BaseModel):
    config: dict[str, Any] | None
    revision: int
    updated_by: str | None = None
    updated_at: datetime | None = None
    sections: list[SectionInfo]


class SiteConfigIn(BaseModel):
    config: dict[str, Any]
    base_revision: int = Field(ge=0)


class SiteConfigSaved(BaseModel):
    revision: int


class PublicSiteConfig(BaseModel):
    configured: bool
    pixels: dict[str, Any] | None = None
    sections: list[dict[str, Any]] | None = None
    updated_at: str | None = None


def _who(admin: AdminUser) -> str:
    return str(getattr(admin, "email", None) or getattr(admin, "admin_user_id", "") or "admin")


@admin_router.get("", response_model=SiteConfigOut, summary="The landing's pixels and home sections")
async def get_site_config(
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_marketing_session),
) -> SiteConfigOut:
    row = await SiteConfigRepository(session).get(site.CONFIG_KEY)
    return SiteConfigOut(
        config=(row or {}).get("config"),
        revision=int(row["revision"]) if row else 0,
        updated_by=(row or {}).get("updated_by"),
        updated_at=(row or {}).get("updated_at"),
        sections=[SectionInfo(**s) for s in site.KNOWN_SECTIONS],
    )


@admin_router.put("", response_model=SiteConfigSaved, summary="Save (409 when it changed meanwhile)")
async def save_site_config(
    body: SiteConfigIn,
    admin: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_marketing_session),
) -> SiteConfigSaved:
    try:
        config = site.validate_site_config(body.config)
    except site.SiteConfigError as exc:
        raise HTTPException(status_code=422, detail={"message": "site config is not valid", "errors": exc.errors}) from exc
    try:
        revision = await SiteConfigRepository(session).save(site.CONFIG_KEY, config, base_revision=body.base_revision, by=_who(admin))
    except SiteConfigConflict as exc:
        raise HTTPException(status_code=409, detail={"message": "the site config changed meanwhile", "current_revision": exc.current}) from exc
    logger.info("marketing_site_config_saved", extra={"revision": revision, "by": _who(admin)})
    return SiteConfigSaved(revision=revision)


@public_router.get("/site-config", response_model=PublicSiteConfig, summary="Landing runtime config (public)")
async def public_site_config(response: Response, session: AsyncSession = Depends(get_marketing_session)) -> PublicSiteConfig:
    """Pixels and section order for the landing. Never fails: on any error the landing keeps its defaults."""
    response.headers["Cache-Control"] = "public, max-age=60"
    try:
        row = await SiteConfigRepository(session).get(site.CONFIG_KEY)
    except Exception as exc:  # noqa: BLE001 - the landing must always get an answer
        logger.warning("marketing_site_config_read_failed", extra={"error": str(exc)[:200]})
        row = None
    return PublicSiteConfig(**site.public_view((row or {}).get("config"), (row or {}).get("updated_at")))
