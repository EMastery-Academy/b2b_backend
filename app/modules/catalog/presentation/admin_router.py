"""Admin curation of the B2B showcase: trusted companies, success stories, stat cards.

Gated by `catalog:read|write`. Deletes are soft (`is_published = false`) and every mutation is
written to the audit log (`iam.audit_log`).
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Annotated
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import Settings, get_settings
from app.core.database import get_async_session
from app.core.http import run_admin_call
from app.modules.catalog.application.services import B2BContentService
from app.modules.catalog.domain.models import CompanyRecord, StatRecord, StoryRecord
from app.modules.catalog.presentation.dependencies import get_b2b_content_service
from app.modules.catalog.presentation.schemas import (
    CompanyAdminOut,
    CompanyAdminPage,
    CompanyCreate,
    CompanyUpdate,
    StatAdminListOut,
    StatAdminOut,
    StatUpdate,
    StoryAdminOut,
    StoryAdminPage,
    StoryCompanyOut,
    StoryCreate,
    StoryKind,
    StoryUpdate,
)
from app.modules.identity import AdminUser, get_audit_service, require_permissions
from app.modules.identity.application.services import AuditService
from app.modules.identity.domain.scopes import CATALOG_READ, CATALOG_WRITE

admin_router = APIRouter(prefix="/admin/b2b", tags=["Admin B2B"])


async def _audit(
    audit: AuditService, admin: AdminUser, action: str, entity_type: str, entity_id: UUID,
    before: dict | None, after: dict | None,
) -> None:
    await audit.record(actor=admin, action=action, entity_type=entity_type, entity_id=entity_id, before=before, after=after)

Limit = Annotated[int, Query(ge=1, le=200)]
Offset = Annotated[int, Query(ge=0)]


def _company(record: CompanyRecord) -> CompanyAdminOut:
    return CompanyAdminOut(
        company_id=record.company_id,
        name=record.name,
        name_en=record.name_en,
        industry=record.industry,
        country=record.country,
        logo_url=record.logo_url,
        website_url=record.website_url,
        quote=record.quote,
        is_featured=record.is_featured,
        legacy_company_id=record.legacy_company_id,
        is_published=record.is_published,
        sort_order=record.sort_order,
        created_at=record.created_at,
        updated_at=record.updated_at,
    )


def _story(record: StoryRecord) -> StoryAdminOut:
    return StoryAdminOut(
        story_id=record.story_id,
        kind=record.kind,  # type: ignore[arg-type]
        title=record.title,
        summary=record.summary,
        youtube_video_id=record.youtube_video_id,
        video_url=record.video_url,
        thumbnail_url=record.thumbnail_url,
        duration_seconds=record.duration_seconds,
        views_count=record.views_count,
        likes_count=record.likes_count,
        company=(
            StoryCompanyOut(
                company_id=record.company.company_id,
                name=record.company.name,
                logo_url=record.company.logo_url,
            )
            if record.company is not None
            else None
        ),
        course_title=record.course_title,
        published_at=record.published_at,
        company_legacy_id=record.company_legacy_id,
        is_featured=record.is_featured,
        is_published=record.is_published,
        sort_order=record.sort_order,
        created_at=record.created_at,
        updated_at=record.updated_at,
    )


def _stat(record: StatRecord) -> StatAdminOut:
    return StatAdminOut(
        key=record.key,
        label=record.label,
        label_en=record.label_en,
        value=record.value if record.value is not None else 0,
        suffix=record.suffix,
        source=record.source,  # type: ignore[arg-type]
        sort_order=record.sort_order,
        is_published=record.is_published,
        updated_at=record.updated_at,
    )


@admin_router.get("/companies", response_model=CompanyAdminPage, summary="Trusted companies (admin)")
async def list_companies(
    _admin: AdminUser = Depends(require_permissions(CATALOG_READ)),
    service: B2BContentService = Depends(get_b2b_content_service),
    published: Annotated[bool | None, Query(description="Filter by publication state.")] = None,
    q: Annotated[str | None, Query(max_length=120)] = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> CompanyAdminPage:
    items, total = await service.list_companies(published=published, query=q, limit=limit, offset=offset)
    return CompanyAdminPage(
        items=[_company(item) for item in items], total=total, limit=limit, offset=offset
    )


@admin_router.post(
    "/companies", response_model=CompanyAdminOut, status_code=status.HTTP_201_CREATED,
    summary="Add a trusted company",
)
async def create_company(
    body: CompanyCreate,
    admin: AdminUser = Depends(require_permissions(CATALOG_WRITE)),
    service: B2BContentService = Depends(get_b2b_content_service),
    audit: AuditService = Depends(get_audit_service),
) -> CompanyAdminOut:
    record = await run_admin_call(service.create_company(body.model_dump(exclude_unset=True)))
    await _audit(
        audit, admin, "b2b_company.create", "catalog.b2b_companies", record.company_id, None, asdict(record)
    )
    return _company(record)


@admin_router.patch("/companies/{company_id}", response_model=CompanyAdminOut, summary="Edit a trusted company")
async def update_company(
    company_id: UUID,
    body: CompanyUpdate,
    admin: AdminUser = Depends(require_permissions(CATALOG_WRITE)),
    service: B2BContentService = Depends(get_b2b_content_service),
    audit: AuditService = Depends(get_audit_service),
) -> CompanyAdminOut:
    match = await run_admin_call(service.get_company(company_id))
    values = body.model_dump(exclude_unset=True)
    record = await run_admin_call(service.update_company(company_id, values))
    await _audit(
        audit, admin, "b2b_company.update", "catalog.b2b_companies", company_id,
        asdict(match) if match is not None else None, asdict(record),
    )
    return _company(record)


@admin_router.delete("/companies/{company_id}", response_model=CompanyAdminOut, summary="Unpublish a trusted company")
async def delete_company(
    company_id: UUID,
    admin: AdminUser = Depends(require_permissions(CATALOG_WRITE)),
    service: B2BContentService = Depends(get_b2b_content_service),
    audit: AuditService = Depends(get_audit_service),
) -> CompanyAdminOut:
    match = await run_admin_call(service.get_company(company_id))
    record = await run_admin_call(service.unpublish_company(company_id))
    await _audit(
        audit, admin, "b2b_company.unpublish", "catalog.b2b_companies", company_id,
        asdict(match) if match is not None else None, asdict(record),
    )
    return _company(record)


@admin_router.get("/stories", response_model=StoryAdminPage, summary="Success stories (admin)")
async def list_stories(
    _admin: AdminUser = Depends(require_permissions(CATALOG_READ)),
    service: B2BContentService = Depends(get_b2b_content_service),
    kind: Annotated[StoryKind | None, Query()] = None,
    published: Annotated[bool | None, Query(description="Filter by publication state.")] = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> StoryAdminPage:
    items, total = await service.list_stories(kind=kind, published=published, limit=limit, offset=offset)
    return StoryAdminPage(
        items=[_story(item) for item in items], total=total, limit=limit, offset=offset
    )


@admin_router.post(
    "/stories", response_model=StoryAdminOut, status_code=status.HTTP_201_CREATED,
    summary="Add a success story or review",
)
async def create_story(
    body: StoryCreate,
    admin: AdminUser = Depends(require_permissions(CATALOG_WRITE)),
    service: B2BContentService = Depends(get_b2b_content_service),
    audit: AuditService = Depends(get_audit_service),
) -> StoryAdminOut:
    record = await run_admin_call(service.create_story(body.model_dump(exclude_unset=True)))
    await _audit(
        audit, admin, "b2b_story.create", "catalog.b2b_stories", record.story_id, None, asdict(record)
    )
    return _story(record)


@admin_router.patch("/stories/{story_id}", response_model=StoryAdminOut, summary="Edit a story")
async def update_story(
    story_id: UUID,
    body: StoryUpdate,
    admin: AdminUser = Depends(require_permissions(CATALOG_WRITE)),
    service: B2BContentService = Depends(get_b2b_content_service),
    audit: AuditService = Depends(get_audit_service),
) -> StoryAdminOut:
    match = await run_admin_call(service.get_story(story_id))
    values = body.model_dump(exclude_unset=True)
    record = await run_admin_call(service.update_story(story_id, values))
    await _audit(
        audit, admin, "b2b_story.update", "catalog.b2b_stories", story_id,
        asdict(match) if match is not None else None, asdict(record),
    )
    return _story(record)


@admin_router.delete("/stories/{story_id}", response_model=StoryAdminOut, summary="Unpublish a story")
async def delete_story(
    story_id: UUID,
    admin: AdminUser = Depends(require_permissions(CATALOG_WRITE)),
    service: B2BContentService = Depends(get_b2b_content_service),
    audit: AuditService = Depends(get_audit_service),
) -> StoryAdminOut:
    match = await run_admin_call(service.get_story(story_id))
    record = await run_admin_call(service.unpublish_story(story_id))
    await _audit(
        audit, admin, "b2b_story.unpublish", "catalog.b2b_stories", story_id,
        asdict(match) if match is not None else None, asdict(record),
    )
    return _story(record)


@admin_router.get("/stats", response_model=StatAdminListOut, summary="Stat cards (admin)")
async def list_stats(
    _admin: AdminUser = Depends(require_permissions(CATALOG_READ)),
    service: B2BContentService = Depends(get_b2b_content_service),
) -> StatAdminListOut:
    return StatAdminListOut(items=[_stat(item) for item in await service.list_stats()])


@admin_router.patch("/stats/{stat_key}", response_model=StatAdminOut, summary="Edit a stat card")
async def update_stat(
    stat_key: str,
    body: StatUpdate,
    admin: AdminUser = Depends(require_permissions(CATALOG_WRITE)),
    service: B2BContentService = Depends(get_b2b_content_service),
    audit: AuditService = Depends(get_audit_service),
) -> StatAdminOut:
    before = await service.list_stats()
    match = next((item for item in before if item.key == stat_key), None)
    record = await run_admin_call(service.update_stat(stat_key, body.model_dump(exclude_unset=True)))
    await _audit(
        audit, admin, "b2b_stat.update", "catalog.b2b_stats", _stat_id(stat_key),
        asdict(match) if match is not None else None, asdict(record),
    )
    return _stat(record)


def _stat_id(key: str) -> UUID:
    """Stats are keyed by a string; audits need a UUID. Deterministic, so edits group per key."""
    return uuid5(NAMESPACE_URL, f"b2c:b2b_stats:{key}")


# ------------------------------------------------------------- local copy of the library source


@admin_router.get("/catalog-sync", summary="Local copy of the library's source tables: status")
async def catalog_sync_status(
    _admin: AdminUser = Depends(require_permissions(CATALOG_READ)),
    session: AsyncSession = Depends(get_async_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    from app.modules.catalog.infrastructure.database import (
        sync_source_url,
        use_local_copy,
    )
    from app.modules.catalog.infrastructure.source_sync import sync_status

    return {
        "enabled": settings.catalog_sync_enabled,
        "source_configured": bool(sync_source_url(settings)),
        "interval_seconds": settings.catalog_sync_interval_seconds,
        "reading_local_copy": await use_local_copy(settings),
        "tables": await sync_status(session),
    }


@admin_router.post("/catalog-sync/run", summary="Copy the library's source tables now")
async def catalog_sync_run(
    _admin: AdminUser = Depends(require_permissions(CATALOG_WRITE)),
    session: AsyncSession = Depends(get_async_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    from app.modules.catalog.infrastructure.database import (
        sync_source_session,
        sync_source_url,
    )
    from app.modules.catalog.infrastructure.source_sync import sync_once

    if not sync_source_url(settings):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="No catalog source configured.")
    async with sync_source_session(settings) as source:
        result = await sync_once(session, source)
    return {"rows": result.rows, "skipped": result.skipped}
