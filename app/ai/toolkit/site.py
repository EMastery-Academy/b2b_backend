"""Landing site config (`/admin/crm/site-config`): the B2B landing's tracking pixels and home sections.

Reading is free for marketing readers. Saving changes the live landing for every visitor, so it is
PUBLISH and two steps: the dry run validates the new config and binds the confirm token to the
revision it read; a save that races another edit fails with `conflict` (the route's 409).
"""

from __future__ import annotations

from typing import Any

from pydantic import Field

from app.ai.toolkit._routes import call, dump
from app.ai.toolkit.base import Input, Risk, ToolContext, ToolError, tool
from app.modules.identity.domain.scopes import MARKETING_READ, MARKETING_WRITE

READ = (MARKETING_READ, MARKETING_WRITE)
WRITE = (MARKETING_WRITE,)
TARGET = "site_config:landing"


def _r():  # type: ignore[no-untyped-def]
    from app.modules.marketing.presentation import site_config_router

    return site_config_router


def _session():  # type: ignore[no-untyped-def]
    from app.modules.marketing.infrastructure.database import marketing_session

    return marketing_session()


class GetIn(Input):
    pass


@tool("site.config_get", title="Landing site config", scopes=READ)
async def config_get(ctx: ToolContext, data: GetIn) -> dict[str, Any]:
    """The landing's pixels and home sections, its revision (send it back as base_revision), who saved it
    last, and the known sections with their default visibility."""
    async with _session() as session:
        return dump(await call(_r().get_site_config(_=ctx.user, session=session)))


class SaveIn(Input):
    config: dict[str, Any] = Field(description="The whole config (pixels, sections), as site.config_get returns it")
    base_revision: int = Field(ge=0, description="The revision you read")
    dry_run: bool = True
    confirm_token: str | None = None


@tool("site.config_save", title="Save the landing site config", scopes=WRITE, risk=Risk.PUBLISH)
async def config_save(ctx: ToolContext, data: SaveIn) -> dict[str, Any]:
    """Replace the landing config; live for every visitor at once. Two steps: dry run (validates, returns
    the normalized config and a confirm_token bound to base_revision), then confirm."""
    from app.modules.marketing.domain import site_config as site

    try:
        normalized = site.validate_site_config(data.config)
    except site.SiteConfigError as exc:
        raise ToolError("validation_failed", "site config is not valid",
                        issues=[{"message": str(e), "level": "error"} for e in exc.errors]) from exc
    if data.dry_run:
        async with _session() as session:
            current = await call(_r().get_site_config(_=ctx.user, session=session))
        if current.revision != data.base_revision:
            raise ToolError("conflict", "the site config changed meanwhile: read it again",
                            current_revision=current.revision)
        return {"dry_run": True, "base_revision": data.base_revision, "before": current.config,
                "after": normalized, "confirm_token": ctx.confirm_token(TARGET, data.base_revision)}
    ctx.check_confirm(data.confirm_token, TARGET, data.base_revision)
    r = _r()
    async with _session() as session:
        saved = await call(r.save_site_config(body=r.SiteConfigIn(config=data.config, base_revision=data.base_revision),
                                              admin=ctx.user, session=session))
    ctx.record("site_config.saved", "marketing.site_config", "landing", {"revision": data.base_revision},
               {"revision": saved.revision})
    return {"revision": saved.revision}
