"""`/admin/ai`: what the dashboard's "AI access" and consent pages call.

- `GET  /admin/ai/connection`               connector URL, what this admin may grant
- `GET  /admin/ai/tokens` · `POST` · `DELETE /{id}`   personal access tokens (secret shown once)
- `GET  /admin/ai/oauth/requests/{id}`      a pending connection request (consent page)
- `POST /admin/ai/oauth/requests/{id}/approve|deny`
- `GET  /admin/ai/oauth/grants` · `DELETE /{id}`      connected apps

Every write is audited in `iam.audit_log`.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlmodel.ext.asyncio.session import AsyncSession

from app.ai.config import connection_url, offered_scopes, tool_groups
from app.ai.oauth.consent import ConsentForbiddenError, OAuthConsentService
from app.ai.oauth.setup import oauth_enabled, oauth_policy, resource_metadata_url
from app.ai.tokens import AiTokenForbiddenError, AiTokenService, TokenRecord, holds
from app.core.config import Settings, get_settings
from app.core.database import get_async_session
from app.core.mcp.toolkit import CAPABILITIES
from app.modules.identity.application.services import AuditService
from app.modules.identity.domain.models import AdminUser
from app.modules.identity.domain.scopes import AI_FULL_ACCESS, AI_NO_EXPIRY, AI_USE
from app.modules.identity.presentation.dependencies import get_audit_service, get_current_admin, require_permissions

router = APIRouter(prefix="/admin/ai", tags=["admin-ai"])

CAPABILITY_LABELS = {
    "publish": "Publish, pause and resume automations, flows and email templates",
    "destructive": "Cancel runs, revoke pages, remove tags and other changes that are hard to undo",
    "finance": "Send to real people in bulk (segment campaigns)",
}


def _forbidden(exc: Exception) -> HTTPException:
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))


def _service(session: AsyncSession) -> AiTokenService:
    return AiTokenService(session, allowed_scopes=offered_scopes(), groups=tool_groups())


def _consent(session: AsyncSession, settings: Settings) -> OAuthConsentService:
    if not oauth_enabled(settings):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="AI connectors are switched off")
    return OAuthConsentService(session, oauth_policy(settings))


# ---------------------------------------------------------------- connection


class ConnectionOut(BaseModel):
    enabled: bool
    connector_url: str
    resource_metadata_url: str | None
    oauth_enabled: bool
    offered_scopes: list[str]
    capabilities: list[str]
    capability_labels: dict[str, str]
    groups: list[str]
    can_full_access: bool
    can_never_expire: bool


@router.get("/connection", response_model=ConnectionOut)
async def connection(
    admin: AdminUser = Depends(require_permissions(AI_USE)),
    settings: Settings = Depends(get_settings),
) -> ConnectionOut:
    return ConnectionOut(
        enabled=settings.b2b_mcp_enabled, connector_url=connection_url(settings),
        resource_metadata_url=resource_metadata_url(settings), oauth_enabled=oauth_enabled(settings),
        offered_scopes=[scope for scope in offered_scopes() if holds(admin, scope)],
        capabilities=list(CAPABILITIES), capability_labels=CAPABILITY_LABELS, groups=list(tool_groups()),
        can_full_access=holds(admin, AI_FULL_ACCESS), can_never_expire=holds(admin, AI_NO_EXPIRY),
    )


# ---------------------------------------------------------------- tokens


class TokenOut(BaseModel):
    token_id: UUID
    name: str
    token_prefix: str
    scopes: list[str]
    capabilities: list[str]
    groups: list[str]
    full_access: bool
    never_expires: bool
    expires_at: datetime | None
    last_used_at: datetime | None
    last_client: str | None
    status: str
    created_at: datetime


class TokenCreatedOut(TokenOut):
    secret: str


class TokenIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    scopes: list[str] = Field(default_factory=list)
    capabilities: list[str] = Field(default_factory=list)
    groups: list[str] = Field(default_factory=list)
    days: int | None = Field(default=30, ge=1, le=90)
    never_expires: bool = False
    full_access: bool = False


def _token(record: TokenRecord) -> dict[str, Any]:
    return {
        "token_id": record.token_id, "name": record.name, "token_prefix": record.token_prefix,
        "scopes": record.scopes, "capabilities": sorted(record.capabilities), "groups": sorted(record.groups),
        "full_access": record.full_access, "never_expires": record.never_expires, "expires_at": record.expires_at,
        "last_used_at": record.last_used_at, "last_client": record.last_client, "status": record.status(),
        "created_at": record.created_at,
    }


@router.get("/tokens", response_model=list[TokenOut])
async def list_tokens(
    admin: AdminUser = Depends(require_permissions(AI_USE)),
    session: AsyncSession = Depends(get_async_session),
) -> list[dict[str, Any]]:
    return [_token(record) for record in await _service(session).list(admin.admin_user_id)]


@router.post("/tokens", response_model=TokenCreatedOut, status_code=status.HTTP_201_CREATED)
async def create_token(
    payload: TokenIn,
    admin: AdminUser = Depends(require_permissions(AI_USE)),
    session: AsyncSession = Depends(get_async_session),
    audit: AuditService = Depends(get_audit_service),
) -> dict[str, Any]:
    try:
        record, secret = await _service(session).create(
            admin, payload.name, payload.scopes, None if payload.never_expires else payload.days,
            capabilities=payload.capabilities, groups=payload.groups, full_access=payload.full_access)
    except AiTokenForbiddenError as exc:
        raise _forbidden(exc) from exc
    await audit.record(actor=admin, action="ai.token_created", entity_type="ai_token", entity_id=record.token_id,
                       after={"name": record.name, "scopes": record.scopes, "full_access": record.full_access,
                              "never_expires": record.never_expires})
    return {**_token(record), "secret": secret}


@router.delete("/tokens/{token_id}", response_model=TokenOut)
async def revoke_token(
    token_id: UUID,
    admin: AdminUser = Depends(require_permissions(AI_USE)),
    session: AsyncSession = Depends(get_async_session),
    audit: AuditService = Depends(get_audit_service),
) -> dict[str, Any]:
    record = await _service(session).revoke(token_id, admin.admin_user_id)
    await audit.record(actor=admin, action="ai.token_revoked", entity_type="ai_token", entity_id=token_id)
    return _token(record)


# ---------------------------------------------------------------- OAuth consent


class OAuthRequestOut(BaseModel):
    request_id: UUID
    client_id: str
    client_name: str
    client_uri: str | None
    source: str
    redirect_host: str
    redirect_kind: str
    verified: bool
    requested_scopes: list[str]
    offered_scopes: list[str]
    already_connected: bool
    expires_at: datetime
    resource_key: str
    resource_name: str
    resource_url: str
    offered_capabilities: list[str]
    offered_groups: list[str]
    can_full_access: bool
    can_never_expire: bool
    capability_labels: dict[str, str] = Field(default_factory=lambda: dict(CAPABILITY_LABELS))


class OAuthApproveIn(BaseModel):
    scopes: list[str] = Field(default_factory=list)
    capabilities: list[str] = Field(default_factory=list)
    groups: list[str] = Field(default_factory=list)
    full_access: bool = False
    never_expires: bool = False


class OAuthDecisionOut(BaseModel):
    redirect_to: str


class OAuthGrantOut(BaseModel):
    grant_id: UUID
    client_id: str
    client_name: str | None
    scopes: list[str]
    capabilities: list[str]
    groups: list[str]
    full_access: bool
    never_expires: bool
    created_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None


def _grant(grant: Any) -> dict[str, Any]:
    return {
        "grant_id": grant.grant_id, "client_id": grant.client_id, "client_name": grant.client_name,
        "scopes": list(grant.scopes), "capabilities": sorted(grant.capabilities), "groups": sorted(grant.groups),
        "full_access": grant.full_access, "never_expires": grant.never_expires, "created_at": grant.created_at,
        "last_used_at": grant.last_used_at, "revoked_at": grant.revoked_at,
    }


@router.get("/oauth/requests/{request_id}", response_model=OAuthRequestOut)
async def oauth_request(
    request_id: UUID,
    admin: AdminUser = Depends(get_current_admin),
    session: AsyncSession = Depends(get_async_session),
    settings: Settings = Depends(get_settings),
) -> Any:
    try:
        view = await _consent(session, settings).get_request(request_id, admin)
    except ConsentForbiddenError as exc:
        raise _forbidden(exc) from exc
    return OAuthRequestOut(**{name: getattr(view, name) for name in view.__slots__})


@router.post("/oauth/requests/{request_id}/approve", response_model=OAuthDecisionOut)
async def oauth_approve(
    request_id: UUID,
    payload: OAuthApproveIn,
    admin: AdminUser = Depends(get_current_admin),
    session: AsyncSession = Depends(get_async_session),
    settings: Settings = Depends(get_settings),
    audit: AuditService = Depends(get_audit_service),
) -> OAuthDecisionOut:
    try:
        decision = await _consent(session, settings).approve(
            request_id, admin, payload.scopes, capabilities=payload.capabilities, groups=payload.groups,
            full_access=payload.full_access, never_expires=payload.never_expires)
    except ConsentForbiddenError as exc:
        raise _forbidden(exc) from exc
    await audit.record(actor=admin, action="ai.oauth_approved", entity_type="oauth_grant",
                       entity_id=decision.grant_id,
                       after={"client": decision.client_name, "scopes": decision.scopes,
                              "full_access": decision.full_access, "never_expires": decision.never_expires})
    return OAuthDecisionOut(redirect_to=decision.redirect_to)


@router.post("/oauth/requests/{request_id}/deny", response_model=OAuthDecisionOut)
async def oauth_deny(
    request_id: UUID,
    admin: AdminUser = Depends(get_current_admin),
    session: AsyncSession = Depends(get_async_session),
    settings: Settings = Depends(get_settings),
) -> OAuthDecisionOut:
    decision = await _consent(session, settings).deny(request_id, admin)
    return OAuthDecisionOut(redirect_to=decision.redirect_to)


@router.get("/oauth/grants", response_model=list[OAuthGrantOut])
async def oauth_grants(
    admin: AdminUser = Depends(require_permissions(AI_USE)),
    session: AsyncSession = Depends(get_async_session),
    settings: Settings = Depends(get_settings),
) -> list[dict[str, Any]]:
    return [_grant(grant) for grant in await _consent(session, settings).list_grants(admin)]


@router.delete("/oauth/grants/{grant_id}", response_model=OAuthGrantOut)
async def oauth_revoke(
    grant_id: UUID,
    admin: AdminUser = Depends(require_permissions(AI_USE)),
    session: AsyncSession = Depends(get_async_session),
    settings: Settings = Depends(get_settings),
    audit: AuditService = Depends(get_audit_service),
) -> dict[str, Any]:
    grant = await _consent(session, settings).revoke_grant(admin, grant_id)
    await audit.record(actor=admin, action="ai.oauth_revoked", entity_type="oauth_grant", entity_id=grant_id)
    return _grant(grant)


__all__ = ["router"]
