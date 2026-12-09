"""crm.email_documents / crm.email_document_versions (migration 20271202)."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import text
from sqlmodel.ext.asyncio.session import AsyncSession


class RevisionConflict(Exception):
    """The draft changed since the editor loaded it."""

    def __init__(self, current: int) -> None:
        super().__init__(f"draft is at revision {current}")
        self.current = current


def _load(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _dump(doc: dict[str, Any]) -> str:
    return json.dumps(doc, ensure_ascii=False, separators=(",", ":"))


class EmailDocumentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _execute(self, sql: str, params: dict[str, Any] | None = None):
        return await self._session.execute(text(sql), params or {})

    @staticmethod
    def _row(row: Any) -> dict[str, Any]:
        out = dict(row)
        if "draft_json" in out:
            out["draft"] = _load(out.pop("draft_json"))
        if "published_json" in out:
            out["published"] = _load(out.pop("published_json"))
        return out

    async def list(self) -> list[dict[str, Any]]:
        result = await self._execute(
            """
            SELECT template_key, kind, draft_revision, published_version, published_at, published_by,
                   updated_by, updated_at,
                   CASE WHEN published_json IS NOT NULL AND published_json <> draft_json THEN 1 ELSE 0 END AS has_changes
            FROM crm.email_documents ORDER BY template_key
            """
        )
        return [dict(row) for row in result.mappings().all()]

    async def get(self, key: str) -> dict[str, Any] | None:
        result = await self._execute("SELECT * FROM crm.email_documents WHERE template_key = :k", {"k": key})
        row = result.mappings().first()
        return self._row(row) if row else None

    async def published(self, keys: list[str]) -> dict[str, dict[str, Any]]:
        """Published documents for ``keys`` (only those that have one)."""
        if not keys:
            return {}
        names = {f"k{i}": key for i, key in enumerate(keys)}
        result = await self._execute(
            f"""
            SELECT template_key, published_json FROM crm.email_documents
            WHERE published_json IS NOT NULL AND template_key IN ({", ".join(":" + n for n in names)})
            """,
            names,
        )
        out = {}
        for row in result.mappings().all():
            doc = _load(row["published_json"])
            if doc:
                out[row["template_key"]] = doc
        return out

    async def save_draft(self, key: str, kind: str, doc: dict[str, Any], *, base_revision: int, by: str | None) -> int:
        """Write the draft when it is still at ``base_revision`` (0 = no row yet); returns the new revision."""
        if base_revision <= 0:
            existing = await self.get(key)
            if existing is not None:
                raise RevisionConflict(int(existing["draft_revision"]))
            await self._execute(
                """
                INSERT INTO crm.email_documents (template_key, kind, draft_json, draft_revision, updated_by)
                VALUES (:k, :kind, :doc, 1, :by)
                """,
                {"k": key, "kind": kind, "doc": _dump(doc), "by": (by or "")[:120] or None},
            )
            await self._session.commit()
            return 1
        result = await self._execute(
            """
            UPDATE crm.email_documents
            SET draft_json = :doc, draft_revision = draft_revision + 1, updated_by = :by, updated_at = SYSUTCDATETIME()
            WHERE template_key = :k AND draft_revision = :base
            """,
            {"k": key, "doc": _dump(doc), "by": (by or "")[:120] or None, "base": base_revision},
        )
        if result.rowcount != 1:
            await self._session.rollback()
            current = await self.get(key)
            raise RevisionConflict(int(current["draft_revision"]) if current else 0)
        await self._session.commit()
        return base_revision + 1

    async def publish(self, key: str, *, base_revision: int, by: str | None, note: str | None) -> int:
        """Copy the draft to published (if still at ``base_revision``) and keep a version; returns it."""
        row = await self.get(key)
        if row is None or int(row["draft_revision"]) != base_revision:
            raise RevisionConflict(int(row["draft_revision"]) if row else 0)
        result = await self._execute(
            "SELECT ISNULL(MAX(version), 0) + 1 AS v FROM crm.email_document_versions WITH (UPDLOCK, HOLDLOCK) WHERE template_key = :k",
            {"k": key},
        )
        version = int(result.scalar_one())
        params = {"k": key, "v": version, "by": (by or "")[:120] or None, "note": (note or "")[:300] or None}
        await self._execute(
            """
            INSERT INTO crm.email_document_versions (template_key, version, doc_json, published_by, note)
            SELECT template_key, :v, draft_json, :by, :note FROM crm.email_documents WHERE template_key = :k
            """,
            params,
        )
        await self._execute(
            """
            UPDATE crm.email_documents
            SET published_json = draft_json, published_version = :v, published_at = SYSUTCDATETIME(), published_by = :by
            WHERE template_key = :k
            """,
            params,
        )
        await self._session.commit()
        return version

    async def unpublish(self, key: str) -> bool:
        result = await self._execute(
            """
            UPDATE crm.email_documents SET published_json = NULL, published_version = NULL, published_at = NULL, published_by = NULL
            WHERE template_key = :k AND published_json IS NOT NULL
            """,
            {"k": key},
        )
        await self._session.commit()
        return result.rowcount == 1

    async def versions(self, key: str) -> list[dict[str, Any]]:
        result = await self._execute(
            """
            SELECT template_key, version, published_by, published_at, note FROM crm.email_document_versions
            WHERE template_key = :k ORDER BY version DESC
            """,
            {"k": key},
        )
        return [dict(row) for row in result.mappings().all()]

    async def version(self, key: str, version: int) -> dict[str, Any] | None:
        result = await self._execute(
            "SELECT doc_json FROM crm.email_document_versions WHERE template_key = :k AND version = :v",
            {"k": key, "v": version},
        )
        row = result.mappings().first()
        return _load(row["doc_json"]) if row else None
