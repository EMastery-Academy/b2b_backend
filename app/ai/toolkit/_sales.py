"""Shared plumbing for the sales-side tools (leads, pipeline, CRM records).

The `crm` schema may live in another database (`CRM_DATABASE_URL`), so these tools open their own
CRM session like the REST routes do (`get_crm_session`), and map the sales errors to tool errors.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import HTTPException

from app.ai.toolkit.base import ToolError
from app.core.config import get_settings
from app.core.errors import IntegrationUnavailableError, NotFoundError, ValidationError
from app.modules.identity.domain.scopes import (
    CRM_READ,
    CRM_WRITE,
    SALES_READ,
    SALES_WRITE,
)

LEADS_READ = (SALES_READ, SALES_WRITE)
LEADS_WRITE = (SALES_WRITE,)
CRM_RECORDS_READ = (CRM_READ, CRM_WRITE)
CRM_RECORDS_WRITE = (CRM_WRITE,)


@asynccontextmanager
async def crm_db() -> AsyncIterator[Any]:
    from app.modules.sales.infrastructure.database import crm_session

    async with crm_session() as session:
        yield session


def sales_academy_crm_provider() -> Any:
    """The configured CRM provider (raises `unavailable` when none is set up)."""
    from app.modules.integrations.domain.errors import CrmNotConfigured
    from app.modules.integrations.infrastructure.registry import get_crm_provider

    try:
        return get_crm_provider(get_settings())
    except (CrmNotConfigured, IntegrationUnavailableError) as exc:
        raise ToolError("unavailable", f"The CRM is not configured: {exc}") from exc


def sales_academy_crm(session: Any) -> Any:
    """`SalesAcademyCrm` over the configured CRM provider (raises `unavailable` when none is set up)."""
    from app.modules.sales.application.admin_crm import SalesAcademyCrm
    from app.modules.sales.infrastructure.repositories import CrmRepository

    return SalesAcademyCrm(CrmRepository(session), sales_academy_crm_provider(), get_settings())


async def run(awaitable: Any) -> Any:
    """Await a sales call, mapping its errors (and a route's HTTPException) to tool errors."""
    from app.modules.integrations.domain.errors import CrmCapabilityUnavailable, CrmError
    from app.modules.sales.application.admin_crm import OutOfScopeError

    try:
        return await awaitable
    except ToolError:
        raise
    except OutOfScopeError as exc:
        raise ToolError("forbidden", str(exc)) from exc
    except NotFoundError as exc:
        raise ToolError("not_found", str(exc)) from exc
    except ValidationError as exc:
        raise ToolError("invalid_input", str(exc)) from exc
    except CrmCapabilityUnavailable as exc:
        raise ToolError("unavailable", f"{exc} (see crm_permissions)") from exc
    except CrmError as exc:
        raise ToolError("upstream_error", f"The CRM answered: {exc}", retryable=True) from exc
    except HTTPException as exc:
        code = {404: "not_found", 422: "invalid_input", 403: "forbidden", 503: "unavailable"}.get(
            exc.status_code, "upstream_error")
        raise ToolError(code, str(exc.detail)) from exc


def dump(value: Any) -> Any:
    """Pydantic models (route responses) → plain JSON data."""
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, list):
        return [dump(item) for item in value]
    return value


__all__ = ["CRM_RECORDS_READ", "CRM_RECORDS_WRITE", "LEADS_READ", "LEADS_WRITE", "crm_db", "dump", "run",
           "sales_academy_crm"]
