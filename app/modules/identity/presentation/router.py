"""Admin sign-in (``/identity``) and identity administration (``/admin/identity``)."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from app.core.http import run_admin_call
from app.modules.identity.application.services import AuditService, IdentityService
from app.modules.identity.domain.models import AdminUser, ApiKey, InvalidCredentialsError, TokenPair
from app.modules.identity.domain.scopes import AUDIT_READ, IDENTITY_ADMIN, KNOWN_SCOPES
from app.modules.identity.presentation.dependencies import (
    get_audit_service,
    get_current_admin,
    get_identity_service,
    require_permissions,
)
from app.modules.identity.presentation.schemas import (
    AdminResponse,
    ApiKeyResponse,
    CreateAdminRequest,
    CreateApiKeyRequest,
    CreatedApiKeyResponse,
    LoginRequest,
    RefreshRequest,
    TokenResponse,
    UpdateAdminRequest,
)

router = APIRouter(prefix="/identity", tags=["Identity"])
admin_router = APIRouter(prefix="/admin/identity", tags=["Admin: identity"])
_admin = require_permissions(IDENTITY_ADMIN)


def _tokens(pair: TokenPair) -> TokenResponse:
    return TokenResponse(
        access_token=pair.access_token,
        expires_at=pair.access_expires_at,
        refresh_token=pair.refresh_token,
        refresh_expires_at=pair.refresh_expires_at,
    )


def _admin_out(user: AdminUser) -> AdminResponse:
    return AdminResponse(
        admin_user_id=user.admin_user_id,
        email=user.email,
        full_name=user.full_name,
        status=user.status,
        scopes=sorted(user.scopes),
    )


def _key_out(key: ApiKey) -> dict:
    return {
        "api_key_id": key.api_key_id,
        "name": key.name,
        "prefix": key.prefix,
        "scopes": sorted(key.scopes),
        "created_at": key.created_at,
        "last_used_at": key.last_used_at,
        "revoked_at": key.revoked_at,
    }


@router.post("/login", response_model=TokenResponse)
async def login(body: LoginRequest, service: IdentityService = Depends(get_identity_service)) -> TokenResponse:
    try:
        return _tokens(await service.login(body.email, body.password))
    except InvalidCredentialsError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials") from exc


@router.post("/refresh", response_model=TokenResponse)
async def refresh(body: RefreshRequest, service: IdentityService = Depends(get_identity_service)) -> TokenResponse:
    try:
        return _tokens(await service.refresh(body.refresh_token))
    except InvalidCredentialsError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token") from exc


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    request: Request,
    _admin_user: AdminUser = Depends(get_current_admin),
    service: IdentityService = Depends(get_identity_service),
) -> None:
    session_id = getattr(request.state, "admin_session_id", None)
    if session_id is not None:
        await service.logout(session_id)


@router.get("/me", response_model=AdminResponse)
async def me(current: AdminUser = Depends(get_current_admin)) -> AdminResponse:
    return _admin_out(current)


@admin_router.get("/scopes", response_model=list[str])
async def list_scopes(_a: AdminUser = Depends(_admin)) -> list[str]:
    return sorted(KNOWN_SCOPES)


@admin_router.get("/users", response_model=list[AdminResponse])
async def list_users(
    _a: AdminUser = Depends(_admin), service: IdentityService = Depends(get_identity_service)
) -> list[AdminResponse]:
    return [_admin_out(user) for user in await service.list_users()]


@admin_router.post("/users", response_model=AdminResponse, status_code=status.HTTP_201_CREATED)
async def create_user(
    body: CreateAdminRequest,
    admin: AdminUser = Depends(_admin),
    service: IdentityService = Depends(get_identity_service),
    audit: AuditService = Depends(get_audit_service),
) -> AdminResponse:
    user = await run_admin_call(
        service.create_user(email=body.email, full_name=body.full_name, password=body.password, scopes=body.scopes)
    )
    await audit.record(
        actor=admin, action="identity.user.create", entity_type="admin_user", entity_id=user.admin_user_id,
        after={"email": user.email, "scopes": sorted(user.scopes)},
    )
    return _admin_out(user)


@admin_router.patch("/users/{admin_user_id}", response_model=AdminResponse)
async def update_user(
    admin_user_id: UUID,
    body: UpdateAdminRequest,
    admin: AdminUser = Depends(_admin),
    service: IdentityService = Depends(get_identity_service),
    audit: AuditService = Depends(get_audit_service),
) -> AdminResponse:
    user = await run_admin_call(service.update_user(admin_user_id, **body.model_dump(exclude_unset=True)))
    changes = body.model_dump(exclude_unset=True, exclude={"password"})
    if body.password is not None:
        changes["password"] = "changed"
    await audit.record(
        actor=admin, action="identity.user.update", entity_type="admin_user", entity_id=admin_user_id, after=changes
    )
    return _admin_out(user)


@admin_router.get("/api-keys", response_model=list[ApiKeyResponse])
async def list_api_keys(
    _a: AdminUser = Depends(_admin), service: IdentityService = Depends(get_identity_service)
) -> list[ApiKeyResponse]:
    return [ApiKeyResponse(**_key_out(key)) for key in await service.list_api_keys()]


@admin_router.post("/api-keys", response_model=CreatedApiKeyResponse, status_code=status.HTTP_201_CREATED)
async def create_api_key(
    body: CreateApiKeyRequest,
    admin: AdminUser = Depends(_admin),
    service: IdentityService = Depends(get_identity_service),
    audit: AuditService = Depends(get_audit_service),
) -> CreatedApiKeyResponse:
    api_key, key = await run_admin_call(
        service.create_api_key(name=body.name, scopes=body.scopes, created_by=admin.admin_user_id)
    )
    await audit.record(
        actor=admin, action="identity.api_key.create", entity_type="api_key", entity_id=api_key.api_key_id,
        after={"name": api_key.name, "scopes": sorted(api_key.scopes)},
    )
    return CreatedApiKeyResponse(**_key_out(api_key), key=key)


@admin_router.delete("/api-keys/{api_key_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_api_key(
    api_key_id: UUID,
    admin: AdminUser = Depends(_admin),
    service: IdentityService = Depends(get_identity_service),
    audit: AuditService = Depends(get_audit_service),
) -> None:
    await run_admin_call(service.revoke_api_key(api_key_id))
    await audit.record(actor=admin, action="identity.api_key.revoke", entity_type="api_key", entity_id=api_key_id)


@admin_router.get("/audit")
async def list_audit(
    limit: int = Query(default=100, ge=1, le=500),
    entity_type: str | None = Query(default=None, max_length=60),
    _a: AdminUser = Depends(require_permissions(AUDIT_READ, IDENTITY_ADMIN)),
    audit: AuditService = Depends(get_audit_service),
) -> list[dict]:
    return await audit.list(limit=limit, entity_type=entity_type)
