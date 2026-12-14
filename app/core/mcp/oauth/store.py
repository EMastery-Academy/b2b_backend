"""SQL for the MCP OAuth tables (`migrations/20270216_ai_mcp_oauth.sql`).

Raw `text()` like `ai/tokens.py`. Every single-use transition (deciding a consent request, using a
code, rotating a refresh token) is one guarded UPDATE, so two concurrent requests cannot both win.
Secrets (codes, refresh and access tokens) are stored as SHA-256 hashes only.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlmodel.ext.asyncio.session import AsyncSession


def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()

S = "iam"
TOKENS = "ai_tokens"
MAX_GRANTS_PER_ADMIN = 20


@dataclass(slots=True)
class ClientRow:
    client_id: str
    client_name: str | None
    source: str
    metadata: dict[str, Any]
    created_at: datetime
    last_seen_at: datetime | None


@dataclass(slots=True)
class AuthRequestRow:
    request_id: UUID
    client_id: str
    params: dict[str, Any]
    expires_at: datetime
    decided_at: datetime | None


@dataclass(slots=True)
class GrantRow:
    grant_id: UUID
    admin_user_id: UUID
    client_id: str
    client_name: str | None
    scopes: list[str]
    created_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None
    revoked_reason: str | None = None
    resource: str | None = None  # endpoint path; None = the default endpoint (/mcp)
    capabilities: list[str] = field(default_factory=list)
    groups: list[str] = field(default_factory=list)
    full_access: bool = False
    never_expires: bool = False


@dataclass(slots=True)
class CodeRow:
    grant_id: UUID
    client_id: str
    params: dict[str, Any]
    expires_at: datetime
    used_at: datetime | None


@dataclass(slots=True)
class RefreshRow:
    grant_id: UUID
    client_id: str
    scopes: list[str]
    resource: str | None
    expires_at: datetime | None  # None = never
    rotated_at: datetime | None


def _uuid(value: Any) -> UUID:
    return UUID(str(value))


_GRANT_COLUMNS = (
    "g.grant_id, g.admin_user_id, g.client_id, c.client_name, g.scopes_json, g.created_at, g.last_used_at, "
    "g.revoked_at, g.revoked_reason, g.resource, g.capabilities_json, g.tool_groups_json, g.full_access, "
    "g.never_expires"
)


def _grant(row: Any) -> GrantRow:
    m = row._mapping
    return GrantRow(
        grant_id=_uuid(m["grant_id"]), admin_user_id=_uuid(m["admin_user_id"]), client_id=m["client_id"],
        client_name=m["client_name"], scopes=list(json.loads(m["scopes_json"] or "[]")), created_at=m["created_at"],
        last_used_at=m["last_used_at"], revoked_at=m["revoked_at"], revoked_reason=m["revoked_reason"],
        resource=m["resource"], capabilities=list(json.loads(m["capabilities_json"] or "[]")),
        groups=list(json.loads(m["tool_groups_json"] or "[]")), full_access=bool(m["full_access"]),
        never_expires=bool(m["never_expires"]),
    )


class OAuthStore:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def commit(self) -> None:
        await self.session.commit()

    # ------------------------------------------------------------------ clients

    async def get_client(self, client_id: str) -> ClientRow | None:
        row = (await self.session.execute(
            text(f"SELECT client_id, client_name, source, metadata_json, created_at, last_seen_at "
                 f"FROM {S}.oauth_clients WHERE client_id = :id"), {"id": client_id})).first()
        if row is None:
            return None
        m = row._mapping
        return ClientRow(client_id=m["client_id"], client_name=m["client_name"], source=m["source"],
                         metadata=json.loads(m["metadata_json"]), created_at=m["created_at"],
                         last_seen_at=m["last_seen_at"])

    async def save_client(self, client_id: str, name: str | None, source: str, metadata: dict[str, Any]) -> None:
        params = {"id": client_id, "name": (name or "")[:200] or None, "source": source,
                  "meta": json.dumps(metadata, ensure_ascii=False, default=str), "now": utcnow()}
        updated = await self.session.execute(text(
            f"UPDATE {S}.oauth_clients SET client_name = :name, source = :source, metadata_json = :meta, "
            "last_seen_at = :now WHERE client_id = :id"), params)
        if not updated.rowcount:
            await self.session.execute(text(
                f"INSERT INTO {S}.oauth_clients (client_id, client_name, source, metadata_json, created_at, "
                "last_seen_at) VALUES (:id, :name, :source, :meta, :now, :now)"), params)

    async def delete_idle_clients(self, older_than: datetime) -> int:
        """Clients nobody ever connected (no grant) and not seen since `older_than`."""
        result = await self.session.execute(text(
            f"DELETE c FROM {S}.oauth_clients c WHERE COALESCE(c.last_seen_at, c.created_at) < :cutoff "
            f"AND NOT EXISTS (SELECT 1 FROM {S}.oauth_grants g WHERE g.client_id = c.client_id)"),
            {"cutoff": older_than})
        return int(result.rowcount or 0)

    # ------------------------------------------------------------------ consent requests

    async def create_request(self, client_id: str, params: dict[str, Any], expires_at: datetime) -> UUID:
        value = (await self.session.execute(text(
            f"INSERT INTO {S}.oauth_auth_requests (client_id, params_json, expires_at, created_at) "
            "OUTPUT inserted.request_id VALUES (:client, :params, :expires, :now)"),
            {"client": client_id, "params": json.dumps(params, ensure_ascii=False), "expires": expires_at,
             "now": utcnow()})).scalar_one()
        return _uuid(value)

    async def get_request(self, request_id: UUID) -> AuthRequestRow | None:
        row = (await self.session.execute(text(
            f"SELECT request_id, client_id, params_json, expires_at, decided_at FROM {S}.oauth_auth_requests "
            "WHERE request_id = :id"), {"id": str(request_id)})).first()
        if row is None:
            return None
        m = row._mapping
        return AuthRequestRow(request_id=_uuid(m["request_id"]), client_id=m["client_id"],
                              params=json.loads(m["params_json"]), expires_at=m["expires_at"],
                              decided_at=m["decided_at"])

    async def decide_request(self, request_id: UUID) -> bool:
        """Mark a pending, unexpired request decided; False if someone else already did (or it expired)."""
        now = utcnow()
        result = await self.session.execute(text(
            f"UPDATE {S}.oauth_auth_requests SET decided_at = :now "
            "WHERE request_id = :id AND decided_at IS NULL AND expires_at > :now"),
            {"id": str(request_id), "now": now})
        return bool(result.rowcount)

    async def delete_old_requests(self, older_than: datetime) -> int:
        result = await self.session.execute(text(
            f"DELETE FROM {S}.oauth_auth_requests WHERE expires_at < :cutoff"), {"cutoff": older_than})
        return int(result.rowcount or 0)

    # ------------------------------------------------------------------ grants

    async def active_grant(self, admin_user_id: UUID, client_id: str, resource: str | None = None,
                           *, default_resource: str | None = None) -> GrantRow | None:
        """The admin's live grant for this client and endpoint (`resource` path; rows with NULL are for
        `default_resource`)."""
        match = "(g.resource = :resource OR (g.resource IS NULL AND :resource = :default))"
        row = (await self.session.execute(text(
            f"SELECT TOP 1 {_GRANT_COLUMNS} FROM {S}.oauth_grants g "
            f"JOIN {S}.oauth_clients c ON c.client_id = g.client_id "
            f"WHERE g.admin_user_id = :admin AND g.client_id = :client AND g.revoked_at IS NULL AND {match} "
            "ORDER BY g.created_at DESC"), {"admin": str(admin_user_id), "client": client_id,
                                            "resource": resource or default_resource or "/mcp",
                                            "default": default_resource or "/mcp"})).first()
        return _grant(row) if row else None

    async def get_grant(self, grant_id: UUID) -> GrantRow | None:
        row = (await self.session.execute(text(
            f"SELECT {_GRANT_COLUMNS} FROM {S}.oauth_grants g JOIN {S}.oauth_clients c ON c.client_id = g.client_id "
            "WHERE g.grant_id = :id"), {"id": str(grant_id)})).first()
        return _grant(row) if row else None

    async def list_grants(self, admin_user_id: UUID) -> list[GrantRow]:
        rows = (await self.session.execute(text(
            f"SELECT {_GRANT_COLUMNS} FROM {S}.oauth_grants g JOIN {S}.oauth_clients c ON c.client_id = g.client_id "
            "WHERE g.admin_user_id = :admin ORDER BY g.created_at DESC"), {"admin": str(admin_user_id)})).all()
        return [_grant(row) for row in rows]

    async def count_active_grants(self, admin_user_id: UUID) -> int:
        return int((await self.session.execute(text(
            f"SELECT COUNT(*) FROM {S}.oauth_grants WHERE admin_user_id = :admin AND revoked_at IS NULL"),
            {"admin": str(admin_user_id)})).scalar_one())

    async def save_grant(self, admin_user_id: UUID, client_id: str, scopes: list[str], *,
                         resource: str | None = None, default_resource: str | None = None,
                         capabilities: list[str] | None = None, groups: list[str] | None = None,
                         full_access: bool = False, never_expires: bool = False) -> UUID:
        """Reuse the admin's live grant for this client and endpoint (with the newly consented terms) or
        create one."""
        params = {"scopes": json.dumps(sorted(scopes)), "caps": json.dumps(sorted(capabilities or [])),
                  "groups": json.dumps(sorted(groups or [])), "full": 1 if full_access else 0,
                  "never": 1 if never_expires else 0, "resource": resource or default_resource}
        existing = await self.active_grant(admin_user_id, client_id, resource, default_resource=default_resource)
        if existing is not None:
            await self.session.execute(text(
                f"UPDATE {S}.oauth_grants SET scopes_json = :scopes, capabilities_json = :caps, "
                "tool_groups_json = :groups, full_access = :full, never_expires = :never, "
                "resource = COALESCE(resource, :resource) WHERE grant_id = :id"),
                {**params, "id": str(existing.grant_id)})
            return existing.grant_id
        value = (await self.session.execute(text(
            f"INSERT INTO {S}.oauth_grants (admin_user_id, client_id, scopes_json, created_at, resource, "
            "capabilities_json, tool_groups_json, full_access, never_expires) "
            "OUTPUT inserted.grant_id VALUES (:admin, :client, :scopes, :now, :resource, :caps, :groups, :full, "
            ":never)"),
            {**params, "admin": str(admin_user_id), "client": client_id, "now": utcnow()})).scalar_one()
        return _uuid(value)

    async def touch_grant(self, grant_id: UUID) -> None:
        await self.session.execute(text(
            f"UPDATE {S}.oauth_grants SET last_used_at = :now WHERE grant_id = :id"),
            {"now": utcnow(), "id": str(grant_id)})

    async def revoke_grant(self, grant_id: UUID, reason: str) -> None:
        """Stop a connected app: the grant, its live access tokens and (implicitly) its refresh tokens."""
        now = utcnow()
        await self.session.execute(text(
            f"UPDATE {S}.oauth_grants SET revoked_at = COALESCE(revoked_at, :now), "
            "revoked_reason = COALESCE(revoked_reason, :reason) WHERE grant_id = :id"),
            {"now": now, "reason": reason[:40], "id": str(grant_id)})
        await self.session.execute(text(
            f"UPDATE {S}.{TOKENS} SET revoked_at = COALESCE(revoked_at, :now) "
            "WHERE grant_id = :id AND revoked_at IS NULL"), {"now": now, "id": str(grant_id)})

    # ------------------------------------------------------------------ codes

    async def create_code(self, code: str, grant_id: UUID, client_id: str, params: dict[str, Any],
                          expires_at: datetime) -> None:
        await self.session.execute(text(
            f"INSERT INTO {S}.oauth_codes (code_hash, grant_id, client_id, params_json, expires_at) "
            "VALUES (:hash, :grant, :client, :params, :expires)"),
            {"hash": hash_secret(code), "grant": str(grant_id), "client": client_id,
             "params": json.dumps(params, ensure_ascii=False), "expires": expires_at})

    async def get_code(self, code: str) -> CodeRow | None:
        row = (await self.session.execute(text(
            f"SELECT grant_id, client_id, params_json, expires_at, used_at FROM {S}.oauth_codes "
            "WHERE code_hash = :hash"), {"hash": hash_secret(code)})).first()
        if row is None:
            return None
        m = row._mapping
        return CodeRow(grant_id=_uuid(m["grant_id"]), client_id=m["client_id"], params=json.loads(m["params_json"]),
                       expires_at=m["expires_at"], used_at=m["used_at"])

    async def use_code(self, code: str) -> bool:
        result = await self.session.execute(text(
            f"UPDATE {S}.oauth_codes SET used_at = :now WHERE code_hash = :hash AND used_at IS NULL"),
            {"now": utcnow(), "hash": hash_secret(code)})
        return bool(result.rowcount)

    # ------------------------------------------------------------------ tokens

    async def create_access_token(self, *, secret: str, admin_user_id: UUID, grant_id: UUID, name: str,
                                  scopes: list[str], expires_at: datetime, capabilities: list[str] | None = None,
                                  groups: list[str] | None = None, full_access: bool = False) -> None:
        await self.session.execute(text(
            f"INSERT INTO {S}.{TOKENS} (admin_user_id, kind, name, token_prefix, token_hash, scopes_json, "
            "expires_at, created_at, grant_id, capabilities_json, tool_groups_json, full_access) "
            "VALUES (:admin, N'oauth', :name, :prefix, :hash, :scopes, :expires, :now, :grant, :caps, :groups, "
            ":full)"),
            {"admin": str(admin_user_id), "name": name[:120], "prefix": secret[:12], "hash": hash_secret(secret),
             "scopes": json.dumps(sorted(scopes)), "expires": expires_at, "now": utcnow(), "grant": str(grant_id),
             "caps": json.dumps(sorted(capabilities or [])), "groups": json.dumps(sorted(groups or [])),
             "full": 1 if full_access else 0})

    async def get_access_token(self, secret: str) -> dict[str, Any] | None:
        row = (await self.session.execute(text(
            f"SELECT grant_id, scopes_json, expires_at, revoked_at FROM {S}.{TOKENS} "
            "WHERE token_hash = :hash AND kind = N'oauth'"), {"hash": hash_secret(secret)})).first()
        if row is None or row._mapping["grant_id"] is None:
            return None
        m = row._mapping
        return {"grant_id": _uuid(m["grant_id"]), "scopes": json.loads(m["scopes_json"]),
                "expires_at": m["expires_at"], "revoked_at": m["revoked_at"]}

    async def create_refresh_token(self, *, secret: str, grant_id: UUID, client_id: str, scopes: list[str],
                                   resource: str | None, expires_at: datetime | None) -> None:
        await self.session.execute(text(
            f"INSERT INTO {S}.oauth_refresh_tokens (token_hash, grant_id, client_id, scopes_json, resource, "
            "expires_at, created_at) VALUES (:hash, :grant, :client, :scopes, :resource, :expires, :now)"),
            {"hash": hash_secret(secret), "grant": str(grant_id), "client": client_id,
             "scopes": json.dumps(sorted(scopes)), "resource": resource, "expires": expires_at, "now": utcnow()})

    async def get_refresh_token(self, secret: str) -> RefreshRow | None:
        row = (await self.session.execute(text(
            f"SELECT grant_id, client_id, scopes_json, resource, expires_at, rotated_at FROM {S}.oauth_refresh_tokens "
            "WHERE token_hash = :hash"), {"hash": hash_secret(secret)})).first()
        if row is None:
            return None
        m = row._mapping
        return RefreshRow(grant_id=_uuid(m["grant_id"]), client_id=m["client_id"],
                          scopes=list(json.loads(m["scopes_json"])), resource=m["resource"],
                          expires_at=m["expires_at"], rotated_at=m["rotated_at"])

    async def rotate_refresh_token(self, secret: str) -> bool:
        result = await self.session.execute(text(
            f"UPDATE {S}.oauth_refresh_tokens SET rotated_at = :now WHERE token_hash = :hash AND rotated_at IS NULL"),
            {"now": utcnow(), "hash": hash_secret(secret)})
        return bool(result.rowcount)
