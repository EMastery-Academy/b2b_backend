"""Raw T-SQL access to the ``iam`` schema. Every write commits its own unit of work."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlmodel.ext.asyncio.session import AsyncSession

from app.modules.identity.domain.models import AdminUser, AdminUserRecord, ApiKey, Session

USER_COLUMNS = "admin_user_id, email, full_name, status, scopes, password_hash, created_at, last_login_at"
KEY_COLUMNS = "api_key_id, name, prefix, scopes, created_at, last_used_at, revoked_at"


def _scopes(raw: str | None) -> frozenset[str]:
    return frozenset(part for part in (raw or "").split(",") if part)


def _join(scopes: frozenset[str]) -> str:
    return ",".join(sorted(scopes))


def _user(row: Any) -> AdminUser:
    return AdminUser(
        admin_user_id=UUID(str(row["admin_user_id"])),
        email=row["email"],
        full_name=row["full_name"],
        status=row["status"],
        scopes=_scopes(row["scopes"]),
    )


def _key(row: Any) -> ApiKey:
    return ApiKey(
        api_key_id=UUID(str(row["api_key_id"])),
        name=row["name"],
        prefix=row["prefix"],
        scopes=_scopes(row["scopes"]),
        created_at=row["created_at"],
        last_used_at=row["last_used_at"],
        revoked_at=row["revoked_at"],
    )


def _session(row: Any) -> Session:
    return Session(
        session_id=UUID(str(row["session_id"])),
        admin_user_id=UUID(str(row["admin_user_id"])),
        refresh_hash=row["refresh_hash"],
        expires_at=row["expires_at"],
        revoked_at=row["revoked_at"],
    )


class SQLIdentityRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _first(self, sql: str, params: dict[str, Any]) -> Any:
        return (await self._session.execute(text(sql), params)).mappings().first()

    async def _all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        return list((await self._session.execute(text(sql), params or {})).mappings().all())

    async def _write(self, sql: str, params: dict[str, Any]) -> Any:
        result = await self._session.execute(text(sql), params)
        row = result.mappings().first() if result.returns_rows else None
        await self._session.commit()
        return row

    # --- users --------------------------------------------------------------------------
    async def get_user_by_email(self, email: str) -> AdminUserRecord | None:
        row = await self._first(f"SELECT {USER_COLUMNS} FROM iam.admin_users WHERE email = :email", {"email": email})
        if row is None:
            return None
        return AdminUserRecord(_user(row), row["password_hash"], row["created_at"], row["last_login_at"])

    async def get_user(self, admin_user_id: UUID) -> AdminUser | None:
        row = await self._first(
            f"SELECT {USER_COLUMNS} FROM iam.admin_users WHERE admin_user_id = :id", {"id": str(admin_user_id)}
        )
        return _user(row) if row else None

    async def list_users(self) -> list[AdminUser]:
        return [_user(row) for row in await self._all(f"SELECT {USER_COLUMNS} FROM iam.admin_users ORDER BY email")]

    async def create_user(
        self, *, email: str, full_name: str | None, password_hash: str, scopes: frozenset[str]
    ) -> AdminUser:
        row = await self._write(
            f"""
            INSERT INTO iam.admin_users (email, full_name, password_hash, scopes)
            OUTPUT {", ".join("inserted." + c.strip() for c in USER_COLUMNS.split(","))}
            VALUES (:email, :full_name, :password_hash, :scopes)
            """,
            {"email": email, "full_name": full_name, "password_hash": password_hash, "scopes": _join(scopes)},
        )
        return _user(row)

    async def update_user(
        self,
        admin_user_id: UUID,
        *,
        full_name: str | None = None,
        status: str | None = None,
        scopes: frozenset[str] | None = None,
        password_hash: str | None = None,
    ) -> AdminUser | None:
        sets: list[str] = ["updated_at = SYSUTCDATETIME()"]
        params: dict[str, Any] = {"id": str(admin_user_id)}
        for column, value in (
            ("full_name", full_name),
            ("status", status),
            ("scopes", _join(scopes) if scopes is not None else None),
            ("password_hash", password_hash),
        ):
            if value is not None:
                sets.append(f"{column} = :{column}")
                params[column] = value
        row = await self._write(
            f"""
            UPDATE iam.admin_users SET {", ".join(sets)}
            OUTPUT {", ".join("inserted." + c.strip() for c in USER_COLUMNS.split(","))}
            WHERE admin_user_id = :id
            """,
            params,
        )
        if row is not None and status == "disabled":
            await self._write(
                "UPDATE iam.sessions SET revoked_at = SYSUTCDATETIME() WHERE admin_user_id = :id AND revoked_at IS NULL",
                {"id": str(admin_user_id)},
            )
        return _user(row) if row else None

    async def touch_login(self, admin_user_id: UUID) -> None:
        await self._write(
            "UPDATE iam.admin_users SET last_login_at = SYSUTCDATETIME() WHERE admin_user_id = :id",
            {"id": str(admin_user_id)},
        )

    # --- sessions -----------------------------------------------------------------------
    async def create_session(self, *, admin_user_id: UUID, refresh_hash: str, expires_at: datetime) -> UUID:
        row = await self._write(
            """
            INSERT INTO iam.sessions (admin_user_id, refresh_hash, expires_at)
            OUTPUT inserted.session_id VALUES (:uid, :hash, :expires)
            """,
            {"uid": str(admin_user_id), "hash": refresh_hash, "expires": expires_at.replace(tzinfo=None)},
        )
        return UUID(str(row["session_id"]))

    async def get_session(self, session_id: UUID) -> Session | None:
        row = await self._first(
            "SELECT session_id, admin_user_id, refresh_hash, expires_at, revoked_at FROM iam.sessions WHERE session_id = :id",
            {"id": str(session_id)},
        )
        return _session(row) if row else None

    async def get_session_by_refresh(self, refresh_hash: str) -> Session | None:
        row = await self._first(
            "SELECT session_id, admin_user_id, refresh_hash, expires_at, revoked_at FROM iam.sessions WHERE refresh_hash = :h",
            {"h": refresh_hash},
        )
        return _session(row) if row else None

    async def rotate_session(self, session_id: UUID, *, refresh_hash: str, expires_at: datetime) -> None:
        await self._write(
            "UPDATE iam.sessions SET refresh_hash = :h, expires_at = :e, rotated_at = SYSUTCDATETIME() WHERE session_id = :id",
            {"h": refresh_hash, "e": expires_at.replace(tzinfo=None), "id": str(session_id)},
        )

    async def revoke_session(self, session_id: UUID) -> None:
        await self._write(
            "UPDATE iam.sessions SET revoked_at = SYSUTCDATETIME() WHERE session_id = :id AND revoked_at IS NULL",
            {"id": str(session_id)},
        )

    # --- API keys -----------------------------------------------------------------------
    async def create_api_key(
        self, *, name: str, prefix: str, key_hash: str, scopes: frozenset[str], created_by: UUID | None
    ) -> ApiKey:
        row = await self._write(
            f"""
            INSERT INTO iam.api_keys (name, prefix, key_hash, scopes, created_by)
            OUTPUT {", ".join("inserted." + c.strip() for c in KEY_COLUMNS.split(","))}
            VALUES (:name, :prefix, :hash, :scopes, :created_by)
            """,
            {
                "name": name,
                "prefix": prefix,
                "hash": key_hash,
                "scopes": _join(scopes),
                "created_by": str(created_by) if created_by else None,
            },
        )
        return _key(row)

    async def get_api_key_by_prefix(self, prefix: str) -> tuple[ApiKey, str] | None:
        row = await self._first(
            f"SELECT {KEY_COLUMNS}, key_hash FROM iam.api_keys WHERE prefix = :prefix", {"prefix": prefix}
        )
        return (_key(row), row["key_hash"]) if row else None

    async def list_api_keys(self) -> list[ApiKey]:
        return [_key(row) for row in await self._all(f"SELECT {KEY_COLUMNS} FROM iam.api_keys ORDER BY created_at DESC")]

    async def revoke_api_key(self, api_key_id: UUID) -> bool:
        row = await self._write(
            """
            UPDATE iam.api_keys SET revoked_at = COALESCE(revoked_at, SYSUTCDATETIME())
            OUTPUT inserted.api_key_id WHERE api_key_id = :id
            """,
            {"id": str(api_key_id)},
        )
        return row is not None

    async def touch_api_key(self, api_key_id: UUID) -> None:
        # At most once a minute per key: intake traffic must not turn into a write per request.
        await self._write(
            """
            UPDATE iam.api_keys SET last_used_at = SYSUTCDATETIME()
            WHERE api_key_id = :id AND (last_used_at IS NULL OR last_used_at < DATEADD(MINUTE, -1, SYSUTCDATETIME()))
            """,
            {"id": str(api_key_id)},
        )

    # --- audit --------------------------------------------------------------------------
    async def record_audit(
        self,
        *,
        actor_kind: str,
        actor_id: UUID | None,
        action: str,
        entity_type: str,
        entity_id: str | None,
        before: dict[str, Any] | None,
        after: dict[str, Any] | None,
    ) -> None:
        await self._write(
            """
            INSERT INTO iam.audit_log (actor_kind, actor_id, action, entity_type, entity_id, before_json, after_json)
            VALUES (:kind, :actor, :action, :etype, :eid, :before, :after)
            """,
            {
                "kind": actor_kind,
                "actor": str(actor_id) if actor_id else None,
                "action": action,
                "etype": entity_type,
                "eid": entity_id,
                "before": json.dumps(before, ensure_ascii=False, default=str) if before is not None else None,
                "after": json.dumps(after, ensure_ascii=False, default=str) if after is not None else None,
            },
        )

    async def list_audit(self, *, limit: int, entity_type: str | None) -> list[dict[str, Any]]:
        where = "WHERE entity_type = :etype" if entity_type else ""
        rows = await self._all(
            f"""
            SELECT TOP (:limit) audit_id, occurred_at, actor_kind, actor_id, action, entity_type, entity_id,
                   before_json, after_json
            FROM iam.audit_log {where} ORDER BY audit_id DESC
            """,
            {"limit": limit, "etype": entity_type},
        )
        return [dict(row) for row in rows]
