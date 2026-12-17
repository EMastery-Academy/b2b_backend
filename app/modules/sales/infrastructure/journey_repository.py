"""``crm.journey_flows`` / ``journey_flow_versions`` / ``journey_runs`` (migration 20270223)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlmodel.ext.asyncio.session import AsyncSession


class JourneyConflict(Exception):
    """The draft changed since the editor loaded it."""

    def __init__(self, current: int) -> None:
        super().__init__(f"draft is at revision {current}")
        self.current = current


def _load(raw: str | None) -> dict[str, Any] | None:
    try:
        value = json.loads(raw) if raw else None
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _dump(graph: dict[str, Any]) -> str:
    return json.dumps(graph, ensure_ascii=False, separators=(",", ":"))


class JourneyRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _execute(self, sql: str, params: dict[str, Any] | None = None):
        return await self._session.execute(text(sql), params or {})

    # ------------------------------------------------------------------ graphs

    async def rows(self) -> dict[str, dict[str, Any]]:
        result = await self._execute(
            """
            SELECT f.*, v.graph_json AS published_json FROM crm.journey_flows f
            LEFT JOIN crm.journey_flow_versions v
              ON v.journey_key = f.journey_key AND v.version = f.published_version
            """)
        out = {}
        for row in result.mappings().all():
            item = dict(row)
            item["draft"] = _load(item.pop("draft_json"))
            item["published"] = _load(item.pop("published_json"))
            item["enabled"] = bool(item["enabled"])
            out[item["journey_key"]] = item
        return out

    async def running_graphs(self) -> list[tuple[str, dict[str, Any]]]:
        """(journey, graph) of every saved version some customer is still going through."""
        result = await self._execute(
            """
            SELECT v.journey_key, v.graph_json FROM crm.journey_flow_versions v
            WHERE EXISTS (SELECT 1 FROM crm.journey_runs r
                          WHERE r.journey_key = v.journey_key AND r.version = v.version AND r.status = N'running')
            """)
        return [(row["journey_key"], _load(row["graph_json"]) or {}) for row in result.mappings().all()]

    async def get(self, key: str) -> dict[str, Any] | None:
        return (await self.rows()).get(key)

    async def _ensure(self, key: str) -> None:
        try:
            await self._execute(
                "INSERT INTO crm.journey_flows (journey_key) SELECT :k WHERE NOT EXISTS "
                "(SELECT 1 FROM crm.journey_flows WITH (UPDLOCK, HOLDLOCK) WHERE journey_key = :k)", {"k": key})
        except IntegrityError:
            await self._session.rollback()

    async def _changed(self, key: str, result: Any) -> None:
        if result.rowcount == 1:
            return
        await self._session.rollback()
        row = await self.get(key)
        raise JourneyConflict(int(row["draft_revision"]) if row else 0)

    async def save_draft(self, key: str, graph: dict[str, Any], *, base_revision: int, by: str | None) -> int:
        await self._ensure(key)
        await self._changed(key, await self._execute(
            """
            UPDATE crm.journey_flows SET draft_json = :graph, draft_revision = draft_revision + 1, updated_by = :by,
              updated_at = SYSUTCDATETIME()
            WHERE journey_key = :k AND draft_revision = :base
            """, {"k": key, "graph": _dump(graph), "by": by, "base": base_revision}))
        await self._session.commit()
        return base_revision + 1

    async def publish(self, key: str, graph: dict[str, Any], *, base_revision: int, by: str | None, note: str | None) -> int:
        """``graph`` (the checked draft) becomes a new live version; returns its number."""
        await self._ensure(key)
        result = await self._execute(
            "SELECT ISNULL(MAX(version), 0) + 1 FROM crm.journey_flow_versions WITH (UPDLOCK, HOLDLOCK) WHERE journey_key = :k",
            {"k": key})
        version = int(result.scalar_one())
        params = {"k": key, "v": version, "by": by, "note": (note or "").strip()[:300] or None, "graph": _dump(graph),
                  "base": base_revision}
        await self._execute(
            "INSERT INTO crm.journey_flow_versions (journey_key, version, graph_json, note, published_by) "
            "VALUES (:k, :v, :graph, :note, :by)", params)
        await self._changed(key, await self._execute(
            """
            UPDATE crm.journey_flows SET published_version = :v, published_at = SYSUTCDATETIME(), published_by = :by,
              updated_by = :by, updated_at = SYSUTCDATETIME(), draft_json = :graph
            WHERE journey_key = :k AND draft_revision = :base
            """, params))
        await self._session.commit()
        return version

    async def reset(self, key: str, *, base_revision: int, by: str | None) -> int:
        """Back to the built-in graph; the published versions stay in the history."""
        await self._ensure(key)
        await self._changed(key, await self._execute(
            """
            UPDATE crm.journey_flows SET draft_json = NULL, published_version = NULL, published_at = NULL,
              published_by = NULL, draft_revision = draft_revision + 1, updated_by = :by, updated_at = SYSUTCDATETIME()
            WHERE journey_key = :k AND draft_revision = :base
            """, {"k": key, "base": base_revision, "by": by}))
        await self._session.commit()
        return base_revision + 1

    async def set_enabled(self, key: str, enabled: bool, *, by: str | None) -> None:
        await self._ensure(key)
        await self._execute(
            "UPDATE crm.journey_flows SET enabled = :on, updated_by = :by, updated_at = SYSUTCDATETIME() WHERE journey_key = :k",
            {"k": key, "on": 1 if enabled else 0, "by": by})
        await self._session.commit()

    async def versions(self, key: str) -> list[dict[str, Any]]:
        result = await self._execute(
            "SELECT version, note, published_by, published_at FROM crm.journey_flow_versions "
            "WHERE journey_key = :k ORDER BY version DESC", {"k": key})
        return [dict(row) for row in result.mappings().all()]

    async def version(self, key: str, version: int) -> dict[str, Any] | None:
        result = await self._execute(
            "SELECT graph_json FROM crm.journey_flow_versions WHERE journey_key = :k AND version = :v",
            {"k": key, "v": version})
        return _load(result.scalar_one_or_none())

    # ------------------------------------------------------------------ runs

    async def record_run(self, workflow_id: str, *, key: str, version: int, lead_id: str | None, deal_id: int | None,
                         status: str, node: str | None, next_run_at: datetime | None, detail: str | None) -> None:
        params = {
            "id": workflow_id, "k": key, "v": version, "lead": lead_id, "deal": deal_id, "status": status,
            "node": node, "detail": (detail or "")[:200] or None,
            "next": next_run_at.astimezone(timezone.utc).replace(tzinfo=None) if next_run_at else None,
        }
        updated = await self._execute(
            """
            UPDATE crm.journey_runs SET status = :status, current_node = :node, next_run_at = :next, detail = :detail,
              version = :v, updated_at = SYSUTCDATETIME()
            WHERE workflow_id = :id
            """, params)
        if updated.rowcount == 0:
            await self._execute(
                """
                INSERT INTO crm.journey_runs (workflow_id, journey_key, version, lead_id, bitrix_deal_id, status,
                  current_node, next_run_at, detail)
                VALUES (:id, :k, :v, :lead, :deal, :status, :node, :next, :detail)
                """, params)
        await self._session.commit()

    async def run_counts(self) -> dict[str, dict[str, int]]:
        result = await self._execute(
            """
            SELECT journey_key, COUNT(*) AS total, SUM(CASE WHEN status = N'running' THEN 1 ELSE 0 END) AS active
            FROM crm.journey_runs GROUP BY journey_key
            """)
        return {row["journey_key"]: {"runs_total": int(row["total"]), "runs_active": int(row["active"] or 0)}
                for row in result.mappings().all()}

    async def runs(self, key: str, *, limit: int = 50) -> list[dict[str, Any]]:
        result = await self._execute(
            f"""
            SELECT TOP {int(limit)} r.workflow_id, r.version, r.status, r.current_node, r.next_run_at, r.detail,
              r.started_at, r.updated_at, r.lead_id, r.bitrix_deal_id, l.full_name, l.company
            FROM crm.journey_runs r LEFT JOIN crm.leads l ON CAST(l.lead_id AS NVARCHAR(36)) = r.lead_id
            WHERE r.journey_key = :k ORDER BY r.updated_at DESC
            """, {"k": key})
        return [dict(row) for row in result.mappings().all()]
