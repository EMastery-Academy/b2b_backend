"""FastAPI dependency wiring for the B2B module."""

from __future__ import annotations

from fastapi import Depends, HTTPException, status
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import Settings, get_settings
from app.core.database import get_async_session
from app.core.errors import ConflictError, IntegrationUnavailableError, NotFoundError, ValidationError
from app.modules.catalog.application.services import B2BContentService, B2BQueryService
from app.modules.catalog.infrastructure.database import get_source_session
from app.modules.catalog.infrastructure.repositories import SQLB2BContentRepository, SQLB2BReadRepository


def get_b2b_read_repository(
    source: AsyncSession = Depends(get_source_session),
    content: AsyncSession = Depends(get_async_session),
    settings: Settings = Depends(get_settings),
) -> SQLB2BReadRepository:
    return SQLB2BReadRepository(source, currency=settings.legacy_order_currency, content_session=content)


def get_b2b_service(repository: SQLB2BReadRepository = Depends(get_b2b_read_repository)) -> B2BQueryService:
    return B2BQueryService(repository)


def get_b2b_content_repository(session: AsyncSession = Depends(get_async_session)) -> SQLB2BContentRepository:
    return SQLB2BContentRepository(session)


def get_b2b_content_service(
    repository: SQLB2BContentRepository = Depends(get_b2b_content_repository),
) -> B2BContentService:
    return B2BContentService(repository)


def raise_http(exc: Exception) -> HTTPException:
    """Map a domain error to its HTTP status (public router keeps a single error shape)."""
    if isinstance(exc, NotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, ConflictError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if isinstance(exc, ValidationError):
        return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))
    if isinstance(exc, IntegrationUnavailableError):
        return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    return HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc))
