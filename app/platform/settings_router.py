"""Admin runtime settings API: ``/admin/settings/integrations`` (non-secret subset of B2C).

Same paths and payloads as the B2C backend's settings router for the listing, the
non-secret update and the revert, so the operations dashboard's Settings page works on
both backends. The secrets, vault, reveal and connection-test endpoints are B2C-only.

Read: ``integrations:read`` or ``integrations:admin``. Write: ``integrations:admin``.
``SETTINGS_RUNTIME_ENABLED=false`` (kill switch, on by default) answers 404 everywhere.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Path, Response, status
from pydantic import BaseModel, Field

from app.core.config import Settings, get_settings
from app.core.settings_runtime import SettingsStoreError, settings_runtime
from app.modules.identity import AdminUser, get_audit_service, require_permissions
from app.modules.identity.application.services import AuditService
from app.modules.identity.domain.scopes import INTEGRATIONS_ADMIN, INTEGRATIONS_READ
from app.platform.settings_store import (
    RuntimeSettingsService,
    SettingNotEditable,
    SettingNotFound,
    SettingsValidationError,
    SQLAppSettingsRepository,
)

# --- schemas (identical to B2C's app/modules/settings/presentation/schemas.py) ---------


class SettingEntryResponse(BaseModel):
    key: str
    field: str
    group: str
    label: str
    kind: str
    secret: bool
    applies: str
    worker_restart: bool = False
    danger: str | None = None
    deprecated: bool = False
    choices: list[str] = Field(default_factory=list)
    hint: str = ""
    value: Any | None = None
    is_set: bool
    source: str
    default: Any | None = None
    fingerprint: str | None = None
    updated_at: datetime | None = None
    updated_by_email: str | None = None
    pending_restart: bool = False
    invalid_reason: str | None = None


class SettingGroupResponse(BaseModel):
    id: str
    label: dict[str, str]
    description: dict[str, str]
    probe: str | None = None
    entries: list[SettingEntryResponse]


class StoreStatusResponse(BaseModel):
    enabled: bool
    db: str
    secrets: str
    secrets_backend: str
    secrets_id: str | None = None
    error: str | None = None
    loaded_at: datetime | None = None
    applied: int = 0
    invalid: dict[str, str] = Field(default_factory=dict)


class VaultStateResponse(BaseModel):
    configured: bool
    reveal_enabled: bool
    ttl_seconds: int
    max_attempts: int


class SettingsOverviewResponse(BaseModel):
    groups: list[SettingGroupResponse]
    store: StoreStatusResponse
    vault: VaultStateResponse


class UpdateValuesRequest(BaseModel):
    values: dict[str, Any] = Field(
        description="Setting key (env-var name) -> value. All values are validated together."
    )


class UpdateResultResponse(BaseModel):
    updated: list[str]
    restart_required: list[str] = Field(default_factory=list)
    fingerprints: dict[str, str] | None = None


# --- wiring -------------------------------------------------------------------------


def dashboard_enabled(settings: Settings = Depends(get_settings)) -> None:
    if not settings.settings_runtime_enabled:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")


def get_runtime_settings_service(
    settings: Settings = Depends(get_settings),
    audit: AuditService = Depends(get_audit_service),
) -> RuntimeSettingsService:
    return RuntimeSettingsService(
        repository=SQLAppSettingsRepository(), runtime=settings_runtime, settings=settings, audit=audit
    )


router = APIRouter(
    prefix="/admin/settings/integrations",
    tags=["Admin: settings"],
    dependencies=[Depends(dashboard_enabled)],
)

_read = require_permissions(INTEGRATIONS_READ, INTEGRATIONS_ADMIN)
_write = require_permissions(INTEGRATIONS_ADMIN)


def _http(exc: Exception) -> HTTPException:
    if isinstance(exc, SettingsValidationError):
        return HTTPException(status_code=422, detail={"errors": exc.errors})
    if isinstance(exc, SettingNotFound):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, SettingNotEditable):
        return HTTPException(status_code=422, detail=str(exc))
    if isinstance(exc, SettingsStoreError):
        return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    raise exc


@router.get(
    "",
    response_model=SettingsOverviewResponse,
    summary="Integrations settings",
    description=(
        "Every managed CRM setting with its effective value and source. Secret values are never "
        "returned (`value` is null) and cannot be changed here. Requires `integrations:read`."
    ),
)
async def list_settings(
    _admin: AdminUser = Depends(_read),
    service: RuntimeSettingsService = Depends(get_runtime_settings_service),
) -> SettingsOverviewResponse:
    return SettingsOverviewResponse.model_validate(await service.overview())


@router.put(
    "",
    response_model=UpdateResultResponse,
    summary="Update non-secret settings",
    description=(
        "Validates and stores non-secret values (all-or-nothing) and applies them without a "
        "redeploy. Returns `422 {errors: {KEY: message}}` when a value is invalid. "
        "Requires `integrations:admin`."
    ),
)
async def update_settings(
    body: UpdateValuesRequest,
    admin: AdminUser = Depends(_write),
    service: RuntimeSettingsService = Depends(get_runtime_settings_service),
) -> UpdateResultResponse:
    try:
        result = await service.update_values(body.values, actor=admin)
    except (SettingsValidationError, SettingNotEditable, SettingNotFound, SettingsStoreError) as exc:
        raise _http(exc) from exc
    return UpdateResultResponse.model_validate(result)


@router.delete(
    "/{key}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revert a setting to its environment value",
    description="Drops the stored override. Requires `integrations:admin`.",
)
async def delete_setting(
    key: str = Path(description="Setting key, e.g. `CRM_TEST_RECIPIENTS`."),
    admin: AdminUser = Depends(_write),
    service: RuntimeSettingsService = Depends(get_runtime_settings_service),
) -> Response:
    try:
        await service.delete_override(key, actor=admin)
    except (SettingsValidationError, SettingNotEditable, SettingNotFound, SettingsStoreError) as exc:
        raise _http(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)
