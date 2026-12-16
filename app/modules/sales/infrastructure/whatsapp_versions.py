"""``crm.whatsapp_versions``: the texts staff saved for WhatsApp messages, newest first."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import text
from sqlmodel.ext.asyncio.session import AsyncSession

COLUMNS = ("message_key, version, template_name, language, category, body, params_json, restored_from, "
           "created_by, created_at")


class WhatsAppVersionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list(self, key: str | None = None) -> list[dict[str, Any]]:
        where = "WHERE message_key = :key " if key else ""
        rows = await self._session.execute(
            text(f"SELECT {COLUMNS} FROM crm.whatsapp_versions {where}ORDER BY message_key, version DESC"),
            {"key": key} if key else {})
        out = []
        for row in rows.mappings().all():
            item = dict(row)
            item["params"] = json.loads(item.pop("params_json") or "[]")
            out.append(item)
        return out

    async def add(self, values: dict[str, Any]) -> None:
        """A concurrent save of the same version number fails on the primary key."""
        await self._session.execute(
            text("INSERT INTO crm.whatsapp_versions (message_key, version, template_name, language, category, body, "
                 "params_json, restored_from, created_by) VALUES (:message_key, :version, :template_name, :language, "
                 ":category, :body, :params_json, :restored_from, :created_by)"),
            {**{k: v for k, v in values.items() if k != "params"},
             "params_json": json.dumps(values["params"], ensure_ascii=False)})
        await self._session.commit()
