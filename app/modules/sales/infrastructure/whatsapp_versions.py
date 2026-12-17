"""``crm.whatsapp_versions``: the texts staff saved for WhatsApp messages, newest first.
``crm.whatsapp_deletions``: the templates staff deleted from the bot."""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import text
from sqlmodel.ext.asyncio.session import AsyncSession

logger = logging.getLogger("app.crm.whatsapp_versions")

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

    # ------------------------------------------------------------------ deletions

    async def deletions(self) -> dict[tuple[str, str], str]:
        """(template name, language) -> the message it belonged to."""
        rows = await self._session.execute(
            text("SELECT template_name, language, message_key FROM crm.whatsapp_deletions"))
        return {(row["template_name"], row["language"]): row["message_key"] for row in rows.mappings().all()}

    async def add_deletion(self, *, name: str, language: str, key: str, provider_id: str | None, components: Any,
                           actor: str | None) -> None:
        await self._session.execute(
            text("INSERT INTO crm.whatsapp_deletions (template_name, language, message_key, provider_id, "
                 "components_json, deleted_by) SELECT :name, :language, :key, :provider_id, :components, :actor "
                 "WHERE NOT EXISTS (SELECT 1 FROM crm.whatsapp_deletions WITH (UPDLOCK, HOLDLOCK) "
                 "WHERE template_name = :name AND language = :language)"),
            {"name": name, "language": language, "key": key, "provider_id": provider_id, "actor": actor,
             "components": json.dumps(components, ensure_ascii=False) if components else None})
        await self._session.commit()

    async def remove_deletion(self, name: str, language: str) -> None:
        await self._session.execute(
            text("DELETE FROM crm.whatsapp_deletions WHERE template_name = :name AND language = :language"),
            {"name": name, "language": language})
        await self._session.commit()


async def deleted_templates() -> set[tuple[str, str]]:
    """The deleted (name, language) pairs, for senders. Unreadable = none: a message is better than none."""
    from app.modules.sales.infrastructure.database import crm_session

    try:
        async with crm_session() as session:
            return set(await WhatsAppVersionRepository(session).deletions())
    except Exception:  # noqa: BLE001
        logger.exception("crm_whatsapp_deletions_unreadable")
        return set()
