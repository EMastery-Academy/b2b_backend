from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from app.core.errors import DomainError


class InvalidCredentialsError(DomainError):
    """Wrong email/password, disabled account or unknown refresh token."""


class InvalidTokenError(DomainError):
    """Malformed, expired or forged access token / API key."""


class IdentityConfigurationError(RuntimeError):
    """The JWT secret is missing or too short."""


@dataclass(frozen=True)
class AdminUser:
    admin_user_id: UUID
    email: str
    full_name: str | None
    status: str
    scopes: frozenset[str] = field(default_factory=frozenset)

    @property
    def is_active(self) -> bool:
        return self.status == "active"


@dataclass(frozen=True)
class AdminUserRecord:
    user: AdminUser
    password_hash: str
    created_at: datetime | None = None
    last_login_at: datetime | None = None


@dataclass(frozen=True)
class Session:
    session_id: UUID
    admin_user_id: UUID
    refresh_hash: str
    expires_at: datetime
    revoked_at: datetime | None = None


@dataclass(frozen=True)
class ApiKey:
    """A machine caller. Only the prefix and a hash of the secret are stored."""

    api_key_id: UUID
    name: str
    prefix: str
    scopes: frozenset[str]
    created_at: datetime | None = None
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None

    @property
    def is_active(self) -> bool:
        return self.revoked_at is None


@dataclass(frozen=True)
class Principal:
    """Who is calling: an admin (people) or an API key (machines)."""

    kind: str  # "admin" | "api_key"
    principal_id: UUID
    name: str
    scopes: frozenset[str]


@dataclass(frozen=True)
class TokenPair:
    access_token: str
    access_expires_at: datetime
    refresh_token: str
    refresh_expires_at: datetime
