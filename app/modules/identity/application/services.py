"""Admin sign-in, sessions, users, API keys and the audit trail."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from app.core.errors import ConflictError, NotFoundError, ValidationError
from app.modules.identity.application.passwords import PasswordHasher
from app.modules.identity.application.ports import IdentityRepositoryPort
from app.modules.identity.application.tokens import TokenService
from app.modules.identity.domain.models import (
    AdminUser,
    ApiKey,
    InvalidCredentialsError,
    InvalidTokenError,
    Principal,
    TokenPair,
)
from app.modules.identity.domain.scopes import is_valid_grant

logger = logging.getLogger(__name__)

MIN_PASSWORD_LENGTH = 12
USER_STATUSES = frozenset({"active", "disabled"})
# Spent on unknown emails too, so response time does not reveal which accounts exist.
_DUMMY_HASH = "pbkdf2_sha256$1$00$00"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def normalize_email(email: str) -> str:
    return email.strip().lower()


def validate_scopes(scopes: list[str] | frozenset[str]) -> frozenset[str]:
    cleaned = frozenset(scope.strip() for scope in scopes if scope.strip())
    unknown = sorted(scope for scope in cleaned if not is_valid_grant(scope))
    if unknown:
        raise ValidationError(f"Unknown scopes: {', '.join(unknown)}")
    return cleaned


def validate_password(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValidationError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters")


class IdentityService:
    def __init__(
        self, repository: IdentityRepositoryPort, tokens: TokenService, hasher: PasswordHasher
    ) -> None:
        self._repo = repository
        self._tokens = tokens
        self._hasher = hasher

    # --- sessions -----------------------------------------------------------------------
    async def login(self, email: str, password: str) -> TokenPair:
        record = await self._repo.get_user_by_email(normalize_email(email))
        if record is None:
            self._hasher.verify(password, _DUMMY_HASH)
            raise InvalidCredentialsError("Invalid credentials")
        if not self._hasher.verify(password, record.password_hash) or not record.user.is_active:
            raise InvalidCredentialsError("Invalid credentials")
        refresh, refresh_hash, refresh_expires = self._tokens.issue_refresh_token()
        session_id = await self._repo.create_session(
            admin_user_id=record.user.admin_user_id, refresh_hash=refresh_hash, expires_at=refresh_expires
        )
        await self._repo.touch_login(record.user.admin_user_id)
        access, access_expires = self._tokens.issue_access_token(
            admin_user_id=record.user.admin_user_id, session_id=session_id
        )
        return TokenPair(access, access_expires, refresh, refresh_expires)

    async def refresh(self, refresh_token: str) -> TokenPair:
        session = await self._repo.get_session_by_refresh(self._tokens.hash_secret(refresh_token))
        if session is None or session.revoked_at is not None or _aware(session.expires_at) <= _now():
            raise InvalidCredentialsError("Invalid refresh token")
        user = await self._repo.get_user(session.admin_user_id)
        if user is None or not user.is_active:
            await self._repo.revoke_session(session.session_id)
            raise InvalidCredentialsError("Invalid refresh token")
        refresh, refresh_hash, refresh_expires = self._tokens.issue_refresh_token()
        await self._repo.rotate_session(session.session_id, refresh_hash=refresh_hash, expires_at=refresh_expires)
        access, access_expires = self._tokens.issue_access_token(
            admin_user_id=user.admin_user_id, session_id=session.session_id
        )
        return TokenPair(access, access_expires, refresh, refresh_expires)

    async def logout(self, session_id: UUID) -> None:
        await self._repo.revoke_session(session_id)

    async def authenticate_access_token(self, token: str) -> tuple[AdminUser, UUID]:
        admin_user_id, session_id = self._tokens.verify_access_token(token)
        session = await self._repo.get_session(session_id)
        if session is None or session.revoked_at is not None or session.admin_user_id != admin_user_id:
            raise InvalidTokenError("Session ended")
        user = await self._repo.get_user(admin_user_id)
        if user is None or not user.is_active:
            raise InvalidTokenError("Account disabled")
        return user, session_id

    async def authenticate_api_key(self, key: str) -> Principal:
        prefix = self._tokens.api_key_prefix(key)
        found = await self._repo.get_api_key_by_prefix(prefix) if prefix else None
        if found is None:
            raise InvalidTokenError("Invalid API key")
        api_key, key_hash = found
        if not api_key.is_active or not self._tokens.secrets_match(key, key_hash):
            raise InvalidTokenError("Invalid API key")
        await self._repo.touch_api_key(api_key.api_key_id)
        return Principal("api_key", api_key.api_key_id, api_key.name, api_key.scopes)

    # --- users --------------------------------------------------------------------------
    async def list_users(self) -> list[AdminUser]:
        return await self._repo.list_users()

    async def create_user(
        self, *, email: str, full_name: str | None, password: str, scopes: list[str]
    ) -> AdminUser:
        email = normalize_email(email)
        if "@" not in email:
            raise ValidationError("A valid email is required")
        validate_password(password)
        if await self._repo.get_user_by_email(email) is not None:
            raise ConflictError("An admin with this email already exists")
        return await self._repo.create_user(
            email=email,
            full_name=(full_name or "").strip() or None,
            password_hash=self._hasher.hash(password),
            scopes=validate_scopes(scopes),
        )

    async def update_user(
        self,
        admin_user_id: UUID,
        *,
        full_name: str | None = None,
        status: str | None = None,
        scopes: list[str] | None = None,
        password: str | None = None,
    ) -> AdminUser:
        if status is not None and status not in USER_STATUSES:
            raise ValidationError(f"status must be one of {sorted(USER_STATUSES)}")
        password_hash = None
        if password is not None:
            validate_password(password)
            password_hash = self._hasher.hash(password)
        user = await self._repo.update_user(
            admin_user_id,
            full_name=full_name,
            status=status,
            scopes=validate_scopes(scopes) if scopes is not None else None,
            password_hash=password_hash,
        )
        if user is None:
            raise NotFoundError("Admin not found")
        return user

    # --- API keys -----------------------------------------------------------------------
    async def create_api_key(
        self, *, name: str, scopes: list[str], created_by: UUID | None
    ) -> tuple[ApiKey, str]:
        name = name.strip()
        if not name:
            raise ValidationError("name is required")
        key, prefix, key_hash = self._tokens.issue_api_key()
        api_key = await self._repo.create_api_key(
            name=name, prefix=prefix, key_hash=key_hash, scopes=validate_scopes(scopes), created_by=created_by
        )
        return api_key, key

    async def list_api_keys(self) -> list[ApiKey]:
        return await self._repo.list_api_keys()

    async def revoke_api_key(self, api_key_id: UUID) -> None:
        if not await self._repo.revoke_api_key(api_key_id):
            raise NotFoundError("API key not found")


class AuditService:
    """Append-only record of admin writes (who, what, before/after)."""

    def __init__(self, repository: IdentityRepositoryPort) -> None:
        self._repo = repository

    async def record(
        self,
        *,
        actor: AdminUser | Principal | None,
        action: str,
        entity_type: str,
        entity_id: str | UUID | None,
        before: dict[str, Any] | None = None,
        after: dict[str, Any] | None = None,
    ) -> None:
        if isinstance(actor, AdminUser):
            kind, actor_id = "admin", actor.admin_user_id
        elif isinstance(actor, Principal):
            kind, actor_id = actor.kind, actor.principal_id
        else:
            kind, actor_id = "system", None
        try:
            await self._repo.record_audit(
                actor_kind=kind,
                actor_id=actor_id,
                action=action,
                entity_type=entity_type,
                entity_id=str(entity_id) if entity_id is not None else None,
                before=before,
                after=after,
            )
        except Exception:  # noqa: BLE001 - the audit trail never fails the admin write
            logger.exception("audit_record_failed", extra={"action": action, "entity_type": entity_type})

    async def list(self, *, limit: int = 100, entity_type: str | None = None) -> list[dict[str, Any]]:
        return await self._repo.list_audit(limit=limit, entity_type=entity_type)
