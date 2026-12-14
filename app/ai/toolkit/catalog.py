"""B2B showcase curation (`/admin/b2b/*`): trusted companies, success stories, stat cards, and the local
copy of the library's source tables (catalog sync).

Same handlers and scopes as the dashboard (`catalog:read|write`), so REST and MCP behave the same.
Creating and editing is WRITE (a new item starts unpublished unless asked). Unpublishing removes an
item from the public landing, so it is DESTRUCTIVE and two steps. The REST audit rows are written as
usual; the tool also records an AI audit row.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any, Literal
from uuid import UUID

from pydantic import Field

from app.ai.toolkit._routes import call, dump
from app.ai.toolkit.base import Input, Risk, ToolContext, ToolError, tool
from app.core.config import get_settings
from app.modules.identity.domain.scopes import CATALOG_READ, CATALOG_WRITE

READ = (CATALOG_READ, CATALOG_WRITE)
WRITE = (CATALOG_WRITE,)

StoryKind = Literal["company_case", "video_review", "graduate_review", "review"]
StatSource = Literal["static", "programs", "categories", "companies", "consultancies", "lessons"]


def _r():  # type: ignore[no-untyped-def]
    from app.modules.catalog.presentation import admin_router

    return admin_router


def _deps(ctx: ToolContext) -> dict[str, Any]:
    from app.modules.catalog.application.services import B2BContentService
    from app.modules.catalog.infrastructure.repositories import SQLB2BContentRepository
    from app.modules.identity.application.services import AuditService
    from app.modules.identity.infrastructure.repositories import SQLIdentityRepository

    return {"service": B2BContentService(SQLB2BContentRepository(ctx.session)),
            "audit": AuditService(SQLIdentityRepository(ctx.session))}


def _service(ctx: ToolContext) -> Any:
    return _deps(ctx)["service"]


# ------------------------------------------------------------------ companies


class CompaniesIn(Input):
    published: bool | None = None
    q: str | None = Field(default=None, max_length=120)
    limit: int = Field(default=50, ge=1, le=200)
    offset: int = Field(default=0, ge=0)


@tool("catalog.companies", title="Trusted companies", scopes=READ)
async def companies(ctx: ToolContext, data: CompaniesIn) -> dict[str, Any]:
    """Trusted companies shown on the landing (published or not), filterable by name."""
    return dump(await call(_r().list_companies(_admin=ctx.user, service=_service(ctx), published=data.published,
                                               q=data.q, limit=data.limit, offset=data.offset)))


class CompanyFields(Input):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    name_en: str | None = Field(default=None, max_length=200)
    industry: str | None = Field(default=None, max_length=120)
    country: str | None = Field(default=None, max_length=120)
    logo_url: str | None = Field(default=None, max_length=1000)
    website_url: str | None = Field(default=None, max_length=500)
    quote: str | None = Field(default=None, max_length=1000)
    is_featured: bool | None = None
    is_published: bool | None = None
    sort_order: int | None = Field(default=None, ge=0)


class CompanySaveIn(CompanyFields):
    company_id: UUID | None = Field(default=None, description="Omit to add a company; give it to edit one")


@tool("catalog.company_save", title="Add or edit a trusted company", scopes=WRITE, risk=Risk.WRITE)
async def company_save(ctx: ToolContext, data: CompanySaveIn) -> dict[str, Any]:
    """Add a company (name required; unpublished unless is_published) or edit the given fields of one."""
    r = _r()
    values = data.model_dump(exclude_unset=True, exclude={"company_id"})
    if data.company_id is None:
        if not values.get("name"):
            raise ToolError("invalid_input", "name is required to add a company")
        out = await call(r.create_company(body=r.CompanyCreate(**values), admin=ctx.user, **_deps(ctx)))
        ctx.record("b2b_company.create", "catalog.b2b_companies", out.company_id, None, values)
    else:
        out = await call(r.update_company(company_id=data.company_id, body=r.CompanyUpdate(**values),
                                          admin=ctx.user, **_deps(ctx)))
        ctx.record("b2b_company.update", "catalog.b2b_companies", data.company_id, None, values)
    return dump(out)


# ------------------------------------------------------------------ stories


class StoriesIn(Input):
    kind: StoryKind | None = None
    published: bool | None = None
    limit: int = Field(default=50, ge=1, le=200)
    offset: int = Field(default=0, ge=0)


@tool("catalog.stories", title="Success stories and reviews", scopes=READ)
async def stories(ctx: ToolContext, data: StoriesIn) -> dict[str, Any]:
    """Success stories, video and graduate reviews shown on the landing."""
    return dump(await call(_r().list_stories(_admin=ctx.user, service=_service(ctx), kind=data.kind,
                                             published=data.published, limit=data.limit, offset=data.offset)))


class StorySaveIn(Input):
    story_id: UUID | None = Field(default=None, description="Omit to add a story; give it to edit one")
    kind: StoryKind | None = None
    title: str | None = Field(default=None, min_length=1, max_length=300)
    summary: str | None = Field(default=None, max_length=1000)
    youtube_video_id: str | None = Field(default=None, max_length=32)
    video_url: str | None = Field(default=None, max_length=500)
    thumbnail_url: str | None = Field(default=None, max_length=1000)
    duration_seconds: int | None = Field(default=None, ge=0)
    views_count: int | None = Field(default=None, ge=0)
    likes_count: int | None = Field(default=None, ge=0)
    company_id: UUID | None = None
    course_title: str | None = Field(default=None, max_length=300)
    is_featured: bool | None = None
    is_published: bool | None = None
    sort_order: int | None = Field(default=None, ge=0)


@tool("catalog.story_save", title="Add or edit a success story", scopes=WRITE, risk=Risk.WRITE)
async def story_save(ctx: ToolContext, data: StorySaveIn) -> dict[str, Any]:
    """Add a story (kind and title required; unpublished unless is_published) or edit the given fields."""
    r = _r()
    values = data.model_dump(exclude_unset=True, exclude={"story_id"})
    if data.story_id is None:
        if not values.get("kind") or not values.get("title"):
            raise ToolError("invalid_input", "kind and title are required to add a story")
        out = await call(r.create_story(body=r.StoryCreate(**values), admin=ctx.user, **_deps(ctx)))
        ctx.record("b2b_story.create", "catalog.b2b_stories", out.story_id, None, _plain(values))
    else:
        out = await call(r.update_story(story_id=data.story_id, body=r.StoryUpdate(**values), admin=ctx.user,
                                        **_deps(ctx)))
        ctx.record("b2b_story.update", "catalog.b2b_stories", data.story_id, None, _plain(values))
    return dump(out)


def _plain(values: dict[str, Any]) -> dict[str, Any]:
    return {key: str(value) if isinstance(value, UUID) else value for key, value in values.items()}


# ------------------------------------------------------------------ unpublish (two steps)


class UnpublishIn(Input):
    kind: Literal["company", "story"]
    id: UUID
    dry_run: bool = True
    confirm_token: str | None = None


@tool("catalog.unpublish", title="Unpublish a company or story", scopes=WRITE, risk=Risk.DESTRUCTIVE)
async def unpublish(ctx: ToolContext, data: UnpublishIn) -> dict[str, Any]:
    """Take a trusted company or story off the public landing (soft: it can be republished with *_save).
    Two steps: dry run shows the item and a confirm_token, then confirm."""
    r = _r()
    target = f"catalog:{data.kind}:{data.id}:unpublish"
    if data.dry_run:
        service = _service(ctx)
        getter = service.get_company if data.kind == "company" else service.get_story
        record = await getter(data.id)
        if record is None:
            raise ToolError("not_found", f"{data.kind} not found")
        item = asdict(record)
        return {"dry_run": True, "item": {k: item.get(k) for k in ("name", "title", "kind", "is_published",
                                                                    "is_featured") if k in item},
                "confirm_token": ctx.confirm_token(target)}
    ctx.check_confirm(data.confirm_token, target)
    if data.kind == "company":
        out = await call(r.delete_company(company_id=data.id, admin=ctx.user, **_deps(ctx)))
    else:
        out = await call(r.delete_story(story_id=data.id, admin=ctx.user, **_deps(ctx)))
    table = "catalog.b2b_companies" if data.kind == "company" else "catalog.b2b_stories"
    ctx.record(f"b2b_{data.kind}.unpublish", table, data.id, None, {"is_published": False})
    return dump(out)


# ------------------------------------------------------------------ stats


class StatsIn(Input):
    pass


@tool("catalog.stats", title="Landing stat cards", scopes=READ)
async def stats(ctx: ToolContext, data: StatsIn) -> dict[str, Any]:
    """The landing's stat cards: key, labels, source (static or a live count), value, suffix, order."""
    return dump(await call(_r().list_stats(_admin=ctx.user, service=_service(ctx))))


class StatUpdateIn(Input):
    key: str = Field(min_length=1, max_length=60)
    label_ar: str | None = Field(default=None, min_length=1, max_length=120)
    label_en: str | None = Field(default=None, max_length=120)
    source: StatSource | None = None
    value: int | None = Field(default=None, ge=0)
    suffix: str | None = Field(default=None, max_length=16)
    sort_order: int | None = Field(default=None, ge=0)
    is_published: bool | None = None


@tool("catalog.stat_update", title="Edit a stat card", scopes=WRITE, risk=Risk.WRITE)
async def stat_update(ctx: ToolContext, data: StatUpdateIn) -> dict[str, Any]:
    """Edit the given fields of one stat card (by key)."""
    r = _r()
    values = data.model_dump(exclude_unset=True, exclude={"key"})
    out = await call(r.update_stat(stat_key=data.key, body=r.StatUpdate(**values), admin=ctx.user, **_deps(ctx)))
    ctx.record("b2b_stat.update", "catalog.b2b_stats", r._stat_id(data.key), None, values)
    return dump(out)


# ------------------------------------------------------------------ catalog sync


class SyncStatusIn(Input):
    pass


@tool("catalog.sync_status", title="Catalog sync status", scopes=READ)
async def sync_status(ctx: ToolContext, data: SyncStatusIn) -> dict[str, Any]:
    """The local copy of the library's source tables: enabled, source configured, interval, whether reads
    use the local copy, and per-table row counts and last copy time."""
    return await call(_r().catalog_sync_status(_admin=ctx.user, session=ctx.session, settings=get_settings()))


class SyncRunIn(Input):
    pass


@tool("catalog.sync_run", title="Copy the library source now", scopes=WRITE, risk=Risk.WRITE)
async def sync_run(ctx: ToolContext, data: SyncRunIn) -> dict[str, Any]:
    """Copy the library's source tables into the local copy now (read-only on the source). Fails with
    `conflict` when no source is configured."""
    out = await call(_r().catalog_sync_run(_admin=ctx.user, session=ctx.session, settings=get_settings()))
    ctx.record("catalog_sync.run", "catalog.sync", None, None, None)
    return out
