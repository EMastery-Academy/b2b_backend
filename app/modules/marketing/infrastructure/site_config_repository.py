"""crm.site_config (migration 20270212): one JSON row per config key, optimistic revision."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import text
from sqlmodel.ext.asyncio.session import AsyncSession


class SiteConfigConflict(Exception):
    def __init__(self, current: int) -> None:
        super().__init__(f"site config is at revision {current}")
        self.current = current


class SiteConfigRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, key: str) -> dict[str, Any] | None:
        result = await self._session.execute(
            text("SELECT config_key, value_json, revision, updated_by, updated_at FROM crm.site_config WHERE config_key = :k"),
            {"k": key},
        )
        row = result.mappings().first()
        if row is None:
            return None
        try:
            value = json.loads(row["value_json"] or "null")
        except ValueError:
            value = None
        return {**dict(row), "config": value if isinstance(value, dict) else None}

    async def save(self, key: str, config: dict[str, Any], *, base_revision: int, by: str | None) -> int:
        """Write when still at ``base_revision`` (0 = no row yet); returns the new revision."""
        payload = json.dumps(config, ensure_ascii=False, separators=(",", ":"))
        who = (by or "")[:120] or None
        if base_revision <= 0:
            current = await self.get(key)
            if current is not None:
                raise SiteConfigConflict(int(current["revision"]))
            await self._session.execute(
                text("INSERT INTO crm.site_config (config_key, value_json, revision, updated_by) VALUES (:k, :v, 1, :by)"),
                {"k": key, "v": payload, "by": who},
            )
            await self._session.commit()
            return 1
        result = await self._session.execute(
            text(
                """
                UPDATE crm.site_config SET value_json = :v, revision = revision + 1, updated_by = :by,
                       updated_at = SYSUTCDATETIME()
                WHERE config_key = :k AND revision = :base
                """
            ),
            {"k": key, "v": payload, "by": who, "base": base_revision},
        )
        if result.rowcount != 1:
            await self._session.rollback()
            current = await self.get(key)
            raise SiteConfigConflict(int(current["revision"]) if current else 0)
        await self._session.commit()
        return base_revision + 1
