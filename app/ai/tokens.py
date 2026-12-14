"""AI access tokens (`iam.ai_tokens`): how MCP clients authenticate as a B2B admin.

A token is a prefixed secret (`mb2b_at_`); only its SHA-256 is stored. It acts for the admin who created
it with the *intersection* of its own scopes and the admin's current scopes, and only while the admin is
active and holds `ai:use`, so removing a scope weakens or disables every token at once.

On top of scopes a token carries **capabilities** (`publish`, `destructive`, `finance`) and optional
**tool groups**. **Full access** tokens (scopes `["*"]`, every capability) need `ai:full_access`;
tokens **without an end date** (`expires_at` NULL) need `ai:no_expiry`. Both are re-checked on every
request. OAuth access tokens are `kind = 'oauth'` rows of the same table and also die with their grant.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.errors import DomainError, NotFoundError, ValidationError
from app.core.mcp.toolkit import CAPABILITIES
from app.modules.identity.domain.models import AdminUser
from app.modules.identity.domain.scopes import AI_FULL_ACCESS, AI_NO_EXPIRY, AI_USE, ALL, scope_grants
from app.modules.identity.infrastructure.repositories import SQLIdentityRepository

S = "iam"
PREFIX = "mb2b_at_"
REFRESH_PREFIX = "mb2b_rt_"
MAX_DAYS = 90
MAX_ACTIVE_PER_ADMIN = 10
TOUCH_EVERY = timedelta(minutes=1)
_COLUMNS = ("token_id, admin_user_id, kind, name, token_prefix, scopes_json, capabilities_json, tool_groups_json, "
            "full_access, expires_at, last_used_at, last_client, revoked_at, created_at, grant_id")


def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def holds(admin: AdminUser, scope: str) -> bool:
    return scope_grants(admin.scopes, scope)


@dataclass(slots=True)
class TokenRecord:
    token_id: Any
    admin_user_id: Any
    kind: str
    name: str
    token_prefix: str
    scopes: list[str]
    capabilities: frozenset[str]
    groups: frozenset[str]
    full_access: bool
    expires_at: datetime | None  # None = never
    last_used_at: datetime | None
    last_client: str | None
    revoked_at: datetime | None
    created_at: datetime
    grant_id: Any = None

    @property
    def never_expires(self) -> bool:
        return self.expires_at is None

    def status(self, now: datetime | None = None) -> str:
        if self.revoked_at is not None:
            return "revoked"
        if self.expires_at is None:
            return "active"
        return "expired" if self.expires_at <= (now or utcnow()) else "active"


@dataclass(slots=True)
class Principal:
    """A verified MCP caller: the admin, and the scopes/capabilities this token narrows them to."""

    admin: Any  # app.ai.toolkit.base.AiAdmin
    token_id: Any
    token_name: str
    token_scopes: frozenset[str]
    capabilities: frozenset[str] = frozenset()
    groups: frozenset[str] = frozenset()

    @property
    def scopes(self) -> frozenset[str]:
        return self.token_scopes


class AiTokenForbiddenError(DomainError):
    """The admin may not create this token (no `ai:use`, or scopes broader than their own)."""


class InvalidTokenError(Exception):
    """Missing, unknown, expired or revoked token, or an admin who may not use AI access (401/403)."""

    def __init__(self, message: str, *, forbidden: bool = False) -> None:
        super().__init__(message)
        self.forbidden = forbidden


def _json_set(raw: Any) -> frozenset[str]:
    try:
        values = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return frozenset()
    return frozenset(str(value) for value in values) if isinstance(values, list) else frozenset()


def _record(row: Any) -> TokenRecord:
    m = row._mapping
    return TokenRecord(
        token_id=m["token_id"], admin_user_id=m["admin_user_id"], kind=m["kind"], name=m["name"],
        token_prefix=m["token_prefix"], scopes=list(json.loads(m["scopes_json"] or "[]")),
        capabilities=_json_set(m["capabilities_json"]), groups=_json_set(m["tool_groups_json"]),
        full_access=bool(m["full_access"]), expires_at=m["expires_at"], last_used_at=m["last_used_at"],
        last_client=m["last_client"], revoked_at=m["revoked_at"], created_at=m["created_at"], grant_id=m["grant_id"],
    )


class AiTokenService:
    """Manage and verify AI access tokens for `/mcp`."""

    def __init__(self, session: AsyncSession, *, allowed_scopes: tuple[str, ...] = (),
                 groups: tuple[str, ...] = ()) -> None:
        self._session = session
        self._identity = SQLIdentityRepository(session)
        self.allowed_scopes = allowed_scopes
        self.groups = groups

    # ---------------------------------------------------------------- manage

    async def list(self, admin_user_id: Any) -> list[TokenRecord]:
        rows = (await self._session.execute(
            text(f"SELECT {_COLUMNS} FROM {S}.ai_tokens WHERE admin_user_id = :admin AND kind = N'pat' "
                 "ORDER BY created_at DESC"),
            {"admin": str(admin_user_id)},
        )).all()
        return [_record(row) for row in rows]

    async def create(
        self,
        admin: AdminUser,
        name: str,
        scopes: list[str],
        days: int | None,
        *,
        capabilities: list[str] | None = None,
        groups: list[str] | None = None,
        full_access: bool = False,
    ) -> tuple[TokenRecord, str]:
        """Create a token for `admin`; returns the record and the secret (shown once, never stored).

        `days=None` = never expires (needs `ai:no_expiry`); `full_access` = every scope the admin holds and
        every capability (needs `ai:full_access`; `scopes`/`capabilities`/`groups` are then ignored)."""
        if not holds(admin, AI_USE):
            raise AiTokenForbiddenError(f"Creating AI tokens needs the {AI_USE} scope")
        if full_access:
            if not holds(admin, AI_FULL_ACCESS):
                raise AiTokenForbiddenError(f"Full-access tokens need the {AI_FULL_ACCESS} scope")
            scopes, capabilities, groups = [ALL], list(CAPABILITIES), []
        if days is None and not holds(admin, AI_NO_EXPIRY):
            raise AiTokenForbiddenError(f"Tokens without an end date need the {AI_NO_EXPIRY} scope")
        wanted = sorted(set(scopes))
        unknown = [scope for scope in wanted if not full_access and scope not in self.allowed_scopes]
        if unknown or not wanted:
            raise ValidationError(f"Invalid token scopes; pick from {', '.join(self.allowed_scopes)}")
        wanted_capabilities = sorted(set(capabilities or ()))
        if any(capability not in CAPABILITIES for capability in wanted_capabilities):
            raise ValidationError(f"Invalid capabilities; pick from {', '.join(CAPABILITIES)}")
        wanted_groups = sorted(set(groups or ()))
        if any(group not in self.groups for group in wanted_groups):
            raise ValidationError(f"Invalid tool groups; pick from {', '.join(self.groups) or 'none'}")
        missing = [] if full_access else [scope for scope in wanted if not holds(admin, scope)]
        if missing:
            raise AiTokenForbiddenError(f"You do not hold {', '.join(missing)}; a token cannot exceed your own scopes")
        if days is not None and not 1 <= days <= MAX_DAYS:
            raise ValidationError(f"Expiry must be between 1 and {MAX_DAYS} days")
        now = utcnow()
        active = [token for token in await self.list(admin.admin_user_id) if token.status(now) == "active"]
        if len(active) >= MAX_ACTIVE_PER_ADMIN:
            raise ValidationError(f"At most {MAX_ACTIVE_PER_ADMIN} active tokens; revoke one first")
        secret = PREFIX + secrets.token_urlsafe(30)
        token_id = (await self._session.execute(
            text(f"""
                INSERT INTO {S}.ai_tokens (admin_user_id, kind, name, token_prefix, token_hash, scopes_json,
                    capabilities_json, tool_groups_json, full_access, expires_at, created_at)
                OUTPUT inserted.token_id
                VALUES (:admin, N'pat', :name, :prefix, :hash, :scopes, :caps, :groups, :full, :expires, :now)
            """),
            {"admin": str(admin.admin_user_id), "name": name.strip()[:120] or "AI token", "prefix": secret[:14],
             "hash": hash_secret(secret), "scopes": json.dumps(wanted), "caps": json.dumps(wanted_capabilities),
             "groups": json.dumps(wanted_groups), "full": 1 if full_access else 0,
             "expires": None if days is None else now + timedelta(days=days), "now": now},
        )).scalar_one()
        await self._session.commit()
        return await self.require(token_id, admin.admin_user_id), secret

    async def require(self, token_id: Any, admin_user_id: Any) -> TokenRecord:
        row = (await self._session.execute(
            text(f"SELECT {_COLUMNS} FROM {S}.ai_tokens WHERE token_id = :id AND admin_user_id = :admin"),
            {"id": str(token_id), "admin": str(admin_user_id)},
        )).first()
        if row is None:
            raise NotFoundError("Token not found")
        return _record(row)

    async def revoke(self, token_id: Any, admin_user_id: Any) -> TokenRecord:
        await self.require(token_id, admin_user_id)
        await self._session.execute(
            text(f"UPDATE {S}.ai_tokens SET revoked_at = COALESCE(revoked_at, :now), revoked_by = :admin "
                 "WHERE token_id = :id AND admin_user_id = :admin"),
            {"now": utcnow(), "admin": str(admin_user_id), "id": str(token_id)},
        )
        await self._session.commit()
        return await self.require(token_id, admin_user_id)

    # ---------------------------------------------------------------- verify

    async def verify(self, secret: str | None, *, client: str | None = None) -> Principal:
        if not secret or not secret.startswith(PREFIX) or len(secret) > 200:
            raise InvalidTokenError(f"Send an AI access token (Authorization: Bearer {PREFIX}...)")
        row = (await self._session.execute(
            text(f"SELECT {_COLUMNS} FROM {S}.ai_tokens WHERE token_hash = :hash"), {"hash": hash_secret(secret)},
        )).first()
        if row is None:
            raise InvalidTokenError("Unknown token")
        record = _record(row)
        now = utcnow()
        state = record.status(now)
        if state != "active":
            raise InvalidTokenError(f"This token is {state}")
        admin = await self._identity.get_user(record.admin_user_id)
        if admin is None or not admin.is_active:
            raise InvalidTokenError("The token's admin account is not active")
        if not holds(admin, AI_USE):
            raise InvalidTokenError(f"The admin no longer holds {AI_USE}", forbidden=True)
        if record.full_access and not holds(admin, AI_FULL_ACCESS):
            raise InvalidTokenError(f"Full access needs {AI_FULL_ACCESS}, which the admin no longer holds",
                                    forbidden=True)
        if record.never_expires and record.kind == "pat" and not holds(admin, AI_NO_EXPIRY):
            raise InvalidTokenError(f"A token without an end date needs {AI_NO_EXPIRY}, which the admin no longer "
                                    "holds", forbidden=True)
        name = record.name
        if record.kind == "oauth":
            grant = (await self._session.execute(
                text(f"SELECT g.revoked_at, g.last_used_at, g.never_expires, c.client_name FROM {S}.oauth_grants g "
                     f"JOIN {S}.oauth_clients c ON c.client_id = g.client_id WHERE g.grant_id = :id"),
                {"id": str(record.grant_id)},
            )).first() if record.grant_id else None
            if grant is None or grant._mapping["revoked_at"] is not None:
                raise InvalidTokenError("This connection was revoked; reconnect the app")
            if grant._mapping["never_expires"] and not holds(admin, AI_NO_EXPIRY):
                raise InvalidTokenError(f"A connection without an end date needs {AI_NO_EXPIRY}, which the admin "
                                        "no longer holds; reconnect the app", forbidden=True)
            name = grant._mapping["client_name"] or name
            last = grant._mapping["last_used_at"]
            if last is None or now - last >= TOUCH_EVERY:
                await self._session.execute(
                    text(f"UPDATE {S}.oauth_grants SET last_used_at = :now WHERE grant_id = :id"),
                    {"now": now, "id": str(record.grant_id)},
                )
                await self._session.commit()
        if record.last_used_at is None or now - record.last_used_at >= TOUCH_EVERY:
            await self._session.execute(
                text(f"UPDATE {S}.ai_tokens SET last_used_at = :now, last_client = :client WHERE token_id = :id"),
                {"now": now, "client": (client or record.last_client or "")[:120] or None, "id": str(record.token_id)},
            )
            await self._session.commit()
        from app.ai.toolkit.base import AiAdmin

        return Principal(admin=AiAdmin.of(admin), token_id=record.token_id, token_name=name,
                         token_scopes=frozenset(record.scopes), capabilities=record.capabilities,
                         groups=record.groups)


__all__ = [
    "AiTokenForbiddenError",
    "AiTokenService",
    "InvalidTokenError",
    "PREFIX",
    "Principal",
    "REFRESH_PREFIX",
    "TokenRecord",
    "hash_secret",
    "holds",
    "utcnow",
]
