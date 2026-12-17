"""crm.flow_definitions / crm.flow_versions (migration 20270213; same tables as the B2C backend)."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlmodel.ext.asyncio.session import AsyncSession


class FlowConflict(Exception):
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


def _by(value: str | None) -> str | None:
    return (value or "")[:120] or None


class FlowRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _execute(self, sql: str, params: dict[str, Any] | None = None):
        return await self._session.execute(text(sql), params or {})

    async def list(self, *, include_archived: bool = False) -> list[dict[str, Any]]:
        result = await self._execute(
            f"""
            SELECT f.flow_id, f.name, f.description, f.status, f.draft_revision, f.published_version,
                   f.published_at, f.published_by, f.daily_cap, f.source_builtin, f.updated_by, f.updated_at,
                   f.created_at,
                   (SELECT COUNT(*) FROM crm.marketing_runs r WHERE r.automation = N'flow:' + f.flow_id) AS runs_total,
                   (SELECT COUNT(*) FROM crm.marketing_runs r
                     WHERE r.automation = N'flow:' + f.flow_id AND r.status = N'running') AS runs_active
            FROM crm.flow_definitions f
            {"" if include_archived else "WHERE f.status <> N'archived'"}
            ORDER BY f.updated_at DESC
            """
        )
        return [dict(row) for row in result.mappings().all()]

    async def graphs_in_use(self) -> list[dict[str, Any]]:
        """``{flow_id, name, graph}`` for every draft and live version, plus versions with runs in progress
        (a run does not record its version, so all versions of such a flow count)."""
        result = await self._execute(
            """
            SELECT f.flow_id, f.name, f.draft_json AS graph_json FROM crm.flow_definitions f
            WHERE f.status <> N'archived'
            UNION ALL
            SELECT f.flow_id, f.name, v.graph_json FROM crm.flow_definitions f
            JOIN crm.flow_versions v ON v.flow_id = f.flow_id
            WHERE (f.status <> N'archived' AND v.version = f.published_version)
               OR EXISTS (SELECT 1 FROM crm.marketing_runs r
                          WHERE r.automation = N'flow:' + f.flow_id AND r.status = N'running')
            """
        )
        return [{"flow_id": row["flow_id"], "name": row["name"], "graph": _load(row["graph_json"]) or {}}
                for row in result.mappings().all()]

    async def get(self, flow_id: str) -> dict[str, Any] | None:
        result = await self._execute(
            """
            SELECT f.*, v.graph_json AS published_json FROM crm.flow_definitions f
            LEFT JOIN crm.flow_versions v ON v.flow_id = f.flow_id AND v.version = f.published_version
            WHERE f.flow_id = :id
            """,
            {"id": flow_id},
        )
        row = result.mappings().first()
        if row is None:
            return None
        out = dict(row)
        out["draft"] = _load(out.pop("draft_json"))
        out["published"] = _load(out.pop("published_json"))
        return out

    async def create(
        self, flow_id: str, *, name: str, description: str | None, graph: dict[str, Any], by: str | None,
        source_builtin: str | None = None, daily_cap: int = 500,
    ) -> None:
        await self._execute(
            """
            INSERT INTO crm.flow_definitions
              (flow_id, name, description, draft_json, daily_cap, source_builtin, created_by, updated_by)
            VALUES (:id, :name, :description, :graph, :cap, :builtin, :by, :by)
            """,
            {
                "id": flow_id, "name": name[:120], "description": (description or "")[:500] or None,
                "graph": _dump(graph), "cap": daily_cap, "builtin": source_builtin, "by": _by(by),
            },
        )
        await self._session.commit()

    async def save_draft(
        self, flow_id: str, *, graph: dict[str, Any], base_revision: int, by: str | None,
        name: str | None = None, description: str | None = None, daily_cap: int | None = None,
    ) -> int:
        """Write the draft when it is still at ``base_revision``; returns the new revision."""
        result = await self._execute(
            """
            UPDATE crm.flow_definitions
            SET draft_json = :graph, draft_revision = draft_revision + 1, updated_by = :by,
                updated_at = SYSUTCDATETIME(),
                name = COALESCE(:name, name), description = CASE WHEN :set_desc = 1 THEN :description ELSE description END,
                daily_cap = COALESCE(:cap, daily_cap)
            WHERE flow_id = :id AND draft_revision = :base
            """,
            {
                "id": flow_id, "graph": _dump(graph), "by": _by(by), "base": base_revision,
                "name": name[:120] if name else None,
                "set_desc": 1 if description is not None else 0,
                "description": (description or "")[:500] or None,
                "cap": daily_cap,
            },
        )
        if result.rowcount != 1:
            await self._session.rollback()
            current = await self.get(flow_id)
            raise FlowConflict(int(current["draft_revision"]) if current else 0)
        await self._session.commit()
        return base_revision + 1

    async def publish(self, flow_id: str, *, base_revision: int, by: str | None, note: str | None) -> int:
        """Copy the draft into a new version and make it live; returns the version."""
        row = await self.get(flow_id)
        if row is None or int(row["draft_revision"]) != base_revision:
            raise FlowConflict(int(row["draft_revision"]) if row else 0)
        result = await self._execute(
            "SELECT ISNULL(MAX(version), 0) + 1 AS v FROM crm.flow_versions WITH (UPDLOCK, HOLDLOCK) WHERE flow_id = :id",
            {"id": flow_id},
        )
        version = int(result.scalar_one())
        params = {"id": flow_id, "v": version, "by": _by(by), "note": (note or "")[:300] or None}
        await self._execute(
            """
            INSERT INTO crm.flow_versions (flow_id, version, graph_json, published_by, note)
            SELECT flow_id, :v, draft_json, :by, :note FROM crm.flow_definitions WHERE flow_id = :id
            """,
            params,
        )
        await self._execute(
            """
            UPDATE crm.flow_definitions
            SET published_version = :v, published_at = SYSUTCDATETIME(), published_by = :by, status = N'published',
                updated_at = SYSUTCDATETIME(), updated_by = :by
            WHERE flow_id = :id
            """,
            params,
        )
        await self._session.commit()
        return version

    async def set_status(self, flow_id: str, status: str, *, by: str | None) -> bool:
        result = await self._execute(
            """
            UPDATE crm.flow_definitions SET status = :s, updated_at = SYSUTCDATETIME(), updated_by = :by
            WHERE flow_id = :id
            """,
            {"id": flow_id, "s": status, "by": _by(by)},
        )
        await self._session.commit()
        return result.rowcount == 1

    async def versions(self, flow_id: str) -> list[dict[str, Any]]:
        result = await self._execute(
            """
            SELECT flow_id, version, published_by, published_at, note FROM crm.flow_versions
            WHERE flow_id = :id ORDER BY version DESC
            """,
            {"id": flow_id},
        )
        return [dict(row) for row in result.mappings().all()]

    async def version(self, flow_id: str, version: int) -> dict[str, Any] | None:
        result = await self._execute(
            "SELECT graph_json FROM crm.flow_versions WHERE flow_id = :id AND version = :v",
            {"id": flow_id, "v": version},
        )
        row = result.mappings().first()
        return _load(row["graph_json"]) if row else None

    async def live(self) -> list[dict[str, Any]]:
        """Published flows with their live graph (the trigger dispatcher's view)."""
        result = await self._execute(
            """
            SELECT f.flow_id, f.published_version AS version, f.daily_cap, v.graph_json
            FROM crm.flow_definitions f
            JOIN crm.flow_versions v ON v.flow_id = f.flow_id AND v.version = f.published_version
            WHERE f.status = N'published'
            """
        )
        out = []
        for row in result.mappings().all():
            graph = _load(row["graph_json"])
            if graph:
                out.append({"flow_id": row["flow_id"], "version": int(row["version"]), "daily_cap": int(row["daily_cap"]), "graph": graph})
        return out

    async def status(self, flow_id: str) -> str | None:
        result = await self._execute("SELECT status FROM crm.flow_definitions WHERE flow_id = :id", {"id": flow_id})
        value = result.scalar_one_or_none()
        return str(value) if value is not None else None

    async def starts_since(self, flow_id: str, since: datetime) -> int:
        result = await self._execute(
            "SELECT COUNT(*) FROM crm.marketing_runs WHERE automation = :a AND started_at >= :since",
            {"a": f"flow:{flow_id}", "since": since.replace(tzinfo=None)},
        )
        return int(result.scalar_one())

    async def running_for(self, email_key: str) -> list[str]:
        """Workflow ids of this contact's flow runs still in progress (to deliver awaited events)."""
        result = await self._execute(
            """
            SELECT workflow_id FROM crm.marketing_runs
            WHERE email_key = :k AND automation LIKE N'flow:%' AND status = N'running'
            """,
            {"k": email_key},
        )
        return [str(r) for r in result.scalars().all()]


__all__ = ["FlowConflict", "FlowRepository"]
