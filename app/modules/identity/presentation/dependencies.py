"""Authentication dependencies every module's routers use.

- ``require_permissions(*any_of)`` — an admin (Bearer access token) holding one of the scopes.
- ``require_api_key(scope)`` — a machine caller (``X-Api-Key`` header) holding the scope.
"""

from __future__ import annotations

import hmac
import logging
from collections.abc import Callable
from uuid import UUID

from fastapi import Depends, Header, HTTPException, Request, status
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import Settings, get_settings
from app.core.database import get_async_session
from app.modules.identity.application.passwords import PasswordHasher
from app.modules.identity.application.services import AuditService, IdentityService
from app.modules.identity.application.tokens import TokenService
from app.modules.identity.domain.models import (
    AdminUser,
    IdentityConfigurationError,
    InvalidTokenError,
    Principal,
)
from app.modules.identity.domain.scopes import ALL, scope_grants
from app.modules.identity.infrastructure.repositories import SQLIdentityRepository

logger = logging.getLogger(__name__)

DEV_ADMIN_ID = UUID("00000000-0000-0000-0000-0000000000de")
_UNAUTHORIZED = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="Not authenticated",
    headers={"WWW-Authenticate": "Bearer"},
)


def get_identity_service(
    session: AsyncSession = Depends(get_async_session),
    settings: Settings = Depends(get_settings),
) -> IdentityService:
    try:
        tokens = TokenService(settings)
    except IdentityConfigurationError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    return IdentityService(
        SQLIdentityRepository(session), tokens, PasswordHasher(settings.identity_password_pbkdf2_iterations)
    )


def get_audit_service(session: AsyncSession = Depends(get_async_session)) -> AuditService:
    return AuditService(SQLIdentityRepository(session))


def _bearer(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    return token.strip() if scheme.lower() == "bearer" and token.strip() else None


async def get_current_admin(
    request: Request,
    authorization: str | None = Header(default=None),
    settings: Settings = Depends(get_settings),
    service: IdentityService = Depends(get_identity_service),
) -> AdminUser:
    token = _bearer(authorization)
    if token is None:
        raise _UNAUTHORIZED
    dev_token = settings.identity_dev_token
    if dev_token and settings.is_development and hmac.compare_digest(token, dev_token):
        request.state.admin_session_id = None
        return AdminUser(DEV_ADMIN_ID, "dev@localhost", "Development admin", "active", frozenset({ALL}))
    try:
        user, session_id = await service.authenticate_access_token(token)
    except InvalidTokenError as exc:
        raise _UNAUTHORIZED from exc
    request.state.admin_session_id = session_id
    return user


def require_permissions(*required: str) -> Callable[..., object]:
    """Dependency: the admin must hold at least one of ``required``."""

    async def dependency(current_admin: AdminUser = Depends(get_current_admin)) -> AdminUser:
        if not any(scope_grants(current_admin.scopes, scope) for scope in required):
            logger.warning(
                "admin_permission_denied",
                extra={"admin_user_id": str(current_admin.admin_user_id), "required": list(required)},
            )
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Insufficient permissions")
        return current_admin

    return dependency


def require_api_key(scope: str) -> Callable[..., object]:
    """Dependency: a service API key (``X-Api-Key``) holding ``scope``."""

    async def dependency(
        x_api_key: str | None = Header(default=None),
        service: IdentityService = Depends(get_identity_service),
    ) -> Principal:
        if not x_api_key:
            raise _UNAUTHORIZED
        try:
            principal = await service.authenticate_api_key(x_api_key)
        except InvalidTokenError as exc:
            raise _UNAUTHORIZED from exc
        if not scope_grants(principal.scopes, scope):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Insufficient permissions")
        return principal

    return dependency
