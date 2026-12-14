"""Read-only T-SQL behind the B2B operations dashboard (stats, filtered lists, feeds).

Two classes on purpose: ``SalesDashboardQueries`` reads the journey tables (leads, executions,
steps, tags, inbound events) and ``MarketingDashboardQueries`` the marketing tables (contacts,
signals, runs). In b2b_backend they live in the ``sales`` and ``marketing`` modules respectively,
so keep them free of each other's tables.

Dates: every range is a :class:`DayRange` of KSA days; buckets use ``DATEADD(hour, 3, ...)``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlmodel.ext.asyncio.session import AsyncSession

from app.modules.sales.domain.dashboard import (
    FUNNEL_TAGS,
    LEAD_GROUPS,
    MESSAGE_ACTIONS,
    SIDE_TAGS,
    DayRange,
    funnel_sql,
)

KSA_DAY = "CAST(DATEADD(hour, 3, {col}) AS date)"

LEAD_LIST_COLUMNS = (
    "lead_id, source, status, stage, company, full_name, email, phone, employees_band, sales_employees, "
    "country_code, utm_source, utm_medium, utm_campaign, bitrix_lead_id, bitrix_deal_id, assigned_user_id, "
    "created_at, updated_at, payload_json, bitrix_status_id"
)


NOT_DELETED = "{t}.status <> N'deleted'"
NO_STATUS = "none"  # board column for leads whose CRM status is not known yet


def _like(value: str) -> str:
    """A LIKE pattern matching ``value`` literally anywhere (escapes the LIKE wildcards)."""
    escaped = value.replace("[", "[[]").replace("%", "[%]").replace("_", "[_]")
    return f"%{escaped}%"


class _Base:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _rows(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        result = await self._session.execute(text(sql), params or {})
        return [dict(row) for row in result.mappings().all()]

    async def _scalar(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        return (await self._session.execute(text(sql), params or {})).scalar_one()


class SalesDashboardQueries(_Base):
    # ------------------------------------------------------------------ leads

    async def list_leads(
        self,
        *,
        limit: int,
        offset: int,
        stage: str | None = None,
        q: str | None = None,
        source: str | None = None,
        status: str | None = None,
        bitrix_status: str | None = None,
        utm_source: str | None = None,
        country_code: str | None = None,
        assigned_user_id: int | None = None,
        tag: str | None = None,
        funnel: str | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        clauses: list[str] = []
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if stage:
            clauses.append("l.stage = :stage")
            params["stage"] = stage
        if source:
            clauses.append("l.source = :source")
            params["source"] = source
        if status:
            clauses.append("l.status = :status")
            params["status"] = status
        else:
            clauses.append(NOT_DELETED.format(t="l"))
        if bitrix_status == NO_STATUS:
            clauses.append("l.bitrix_status_id IS NULL")
        elif bitrix_status:
            clauses.append("l.bitrix_status_id = :bitrix_status")
            params["bitrix_status"] = bitrix_status  # a lead deleted in Bitrix is gone from lists and counts
        if utm_source:
            clauses.append("l.utm_source = :utm_source")
            params["utm_source"] = utm_source
        if country_code:
            clauses.append("l.country_code = :country_code")
            params["country_code"] = country_code.upper()
        if assigned_user_id is not None:
            clauses.append("l.assigned_user_id = :assigned_user_id")
            params["assigned_user_id"] = assigned_user_id
        if created_from is not None:
            clauses.append("l.created_at >= :created_from")
            params["created_from"] = created_from
        if created_to is not None:
            clauses.append("l.created_at < :created_to")
            params["created_to"] = created_to
        if tag:
            clauses.append(
                "EXISTS (SELECT 1 FROM crm.lead_tags t WHERE (t.lead_id = l.lead_id"
                " OR (l.bitrix_deal_id IS NOT NULL AND t.bitrix_deal_id = l.bitrix_deal_id)) AND t.tag = :tag)"
            )
            params["tag"] = tag
        if funnel:
            fragment, funnel_params = funnel_sql(funnel)
            clauses.append(fragment)
            params.update(funnel_params)
        if q:
            clauses.append(
                "(l.company LIKE :q OR l.full_name LIKE :q OR l.email LIKE :q OR l.phone LIKE :q"
                " OR CAST(l.bitrix_lead_id AS NVARCHAR(20)) = :q_exact OR CAST(l.bitrix_deal_id AS NVARCHAR(20)) = :q_exact)"
            )
            params["q"] = _like(q.strip())
            params["q_exact"] = q.strip()
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        total = await self._scalar(f"SELECT COUNT(*) FROM crm.leads l {where}", params)
        rows = await self._rows(
            f"""
            SELECT {", ".join("l." + c.strip() for c in LEAD_LIST_COLUMNS.split(","))}
            FROM crm.leads l {where}
            ORDER BY l.created_at DESC OFFSET :offset ROWS FETCH NEXT :limit ROWS ONLY
            """,
            params,
        )
        return rows, int(total)

    async def lead_sa_tags(self) -> dict[str, set[str]]:
        """Every lead's SA-* tags, its converted deal's included (lead id upper-cased)."""
        rows = await self._rows(
            """
            SELECT DISTINCT CAST(l.lead_id AS NVARCHAR(36)) AS lead_id, t.tag
            FROM crm.leads l
            JOIN crm.lead_tags t
              ON t.lead_id = l.lead_id OR (l.bitrix_deal_id IS NOT NULL AND t.bitrix_deal_id = l.bitrix_deal_id)
            WHERE t.tag LIKE N'SA-%' AND l.status <> N'deleted'
            """
        )
        out: dict[str, set[str]] = {}
        for row in rows:
            out.setdefault(str(row["lead_id"]).upper(), set()).add(str(row["tag"]))
        return out

    async def leads_by_stage(self) -> list[dict[str, Any]]:
        """Counts per journey stage for the pipeline board's column headers."""
        return await self._rows(
            "SELECT ISNULL(stage, N'(none)') AS stage, COUNT(*) AS n FROM crm.leads"
            " WHERE status <> N'deleted' GROUP BY stage"
        )

    # ------------------------------------------------------------------ stats

    async def lead_count(self, rng: DayRange) -> int:
        return int(
            await self._scalar(
                "SELECT COUNT(*) FROM crm.leads WHERE created_at >= :start AND created_at < :end"
                " AND status <> N'deleted'",
                {"start": rng.start_utc, "end": rng.end_utc},
            )
        )

    async def tag_counts(self, rng: DayRange) -> dict[str, int]:
        """Distinct subjects that reached each SA-* milestone inside the range."""
        tags = (*FUNNEL_TAGS, *SIDE_TAGS)
        names = {f"t{i}": tag for i, tag in enumerate(tags)}
        rows = await self._rows(
            f"""
            SELECT tag, COUNT(DISTINCT subject_key) AS n FROM crm.lead_tags
            WHERE created_at >= :start AND created_at < :end AND tag IN ({", ".join(":" + k for k in names)})
              AND NOT EXISTS (SELECT 1 FROM crm.leads d WHERE d.status = N'deleted'
                              AND (d.lead_id = crm.lead_tags.lead_id
                                   OR (d.bitrix_deal_id IS NOT NULL AND d.bitrix_deal_id = crm.lead_tags.bitrix_deal_id)))
            GROUP BY tag
            """,
            {"start": rng.start_utc, "end": rng.end_utc, **names},
        )
        return {row["tag"]: int(row["n"]) for row in rows}

    async def leads_daily(self, rng: DayRange, group_by: str) -> list[dict[str, Any]]:
        expr = LEAD_GROUPS[group_by]  # whitelisted SQL expression, never user text
        return await self._rows(
            f"""
            SELECT {KSA_DAY.format(col="created_at")} AS day, {expr} AS [key], COUNT(*) AS n
            FROM crm.leads WHERE created_at >= :start AND created_at < :end AND status <> N'deleted'
            GROUP BY {KSA_DAY.format(col="created_at")}, {expr}
            """,
            {"start": rng.start_utc, "end": rng.end_utc},
        )

    async def lead_breakdown(
        self, rng: DayRange, group_by: str, *, top: int = 10
    ) -> list[dict[str, Any]]:
        expr = LEAD_GROUPS[group_by]
        return await self._rows(
            f"""
            SELECT TOP (:top) {expr} AS [key], COUNT(*) AS n FROM crm.leads
            WHERE created_at >= :start AND created_at < :end AND status <> N'deleted'
            GROUP BY {expr} ORDER BY COUNT(*) DESC
            """,
            {"start": rng.start_utc, "end": rng.end_utc, "top": top},
        )

    async def messages_daily(self, rng: DayRange) -> list[dict[str, Any]]:
        names = {f"a{i}": action for i, action in enumerate(MESSAGE_ACTIONS)}
        return await self._rows(
            f"""
            SELECT {KSA_DAY.format(col="created_at")} AS day, action, status, COUNT(*) AS n
            FROM crm.workflow_steps
            WHERE created_at >= :start AND created_at < :end AND action IN ({", ".join(":" + k for k in names)})
            GROUP BY {KSA_DAY.format(col="created_at")}, action, status
            """,
            {"start": rng.start_utc, "end": rng.end_utc, **names},
        )

    async def journey_counts(self) -> dict[str, int]:
        """Right now: running journeys by kind, and steps that failed in the last 24 hours."""
        rows = await self._rows(
            "SELECT kind, COUNT(*) AS n FROM crm.workflow_executions WHERE status = N'running' GROUP BY kind"
        )
        out = {f"running_{row['kind']}": int(row["n"]) for row in rows}
        out.setdefault("running_lead", 0)
        out.setdefault("running_deal", 0)
        out["failed_steps_24h"] = int(
            await self._scalar(
                "SELECT COUNT(*) FROM crm.workflow_steps WHERE status = N'failed' AND created_at >= DATEADD(hour, -24, SYSUTCDATETIME())"
            )
        )
        return out

    # ------------------------------------------------------------------ deals

    async def list_deals(
        self,
        *,
        limit: int,
        offset: int,
        stage: str | None = None,
        status: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        clauses = ["e.kind = N'deal'"]
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if stage:
            clauses.append("e.stage = :stage")
            params["stage"] = stage
        if status:
            clauses.append("e.status = :status")
            params["status"] = status
        where = " AND ".join(clauses)
        total = await self._scalar(
            f"SELECT COUNT(*) FROM crm.workflow_executions e WHERE {where}", params
        )
        rows = await self._rows(
            f"""
            SELECT e.workflow_id, e.bitrix_entity_id AS bitrix_deal_id, e.stage, e.bitrix_stage_id, e.status,
                   e.current_step, e.next_run_at, e.started_at, e.updated_at,
                   l.lead_id, l.company, l.full_name, l.email, l.phone, l.assigned_user_id, l.sales_employees
            FROM crm.workflow_executions e
            OUTER APPLY (
                SELECT TOP 1 lead_id, company, full_name, email, phone, assigned_user_id, sales_employees
                FROM crm.leads WHERE bitrix_deal_id = e.bitrix_entity_id ORDER BY created_at DESC
            ) l
            WHERE {where}
            ORDER BY e.updated_at DESC OFFSET :offset ROWS FETCH NEXT :limit ROWS ONLY
            """,
            params,
        )
        return rows, int(total)

    # ------------------------------------------------------------------ feeds

    async def list_steps(
        self,
        *,
        limit: int,
        offset: int,
        status: str | None = None,
        action: str | None = None,
        workflow_prefix: str | None = None,
        since: datetime | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        clauses: list[str] = []
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if status:
            clauses.append("s.status = :status")
            params["status"] = status
        if action:
            clauses.append("s.action = :action")
            params["action"] = action
        if workflow_prefix:
            clauses.append("s.workflow_id LIKE :prefix")
            params["prefix"] = (
                workflow_prefix.replace("[", "[[]")
                .replace("%", "[%]")
                .replace("_", "[_]")
                + "%"
            )
        if since is not None:
            clauses.append("s.created_at >= :since")
            params["since"] = since
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        total = await self._scalar(
            f"SELECT COUNT(*) FROM crm.workflow_steps s {where}", params
        )
        rows = await self._rows(
            f"""
            SELECT s.workflow_id, s.step_key, s.action, s.status, s.attempts, s.provider_reference, s.detail, s.error,
                   s.created_at, s.executed_at, e.kind, e.lead_id, e.bitrix_entity_id, l.company, l.full_name
            FROM crm.workflow_steps s
            LEFT JOIN crm.workflow_executions e ON e.workflow_id = s.workflow_id
            LEFT JOIN crm.leads l ON l.lead_id = e.lead_id
            {where}
            ORDER BY s.created_at DESC OFFSET :offset ROWS FETCH NEXT :limit ROWS ONLY
            """,
            params,
        )
        return rows, int(total)

    async def list_inbound_events(
        self,
        *,
        limit: int,
        offset: int,
        source: str | None = None,
        status: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        clauses: list[str] = []
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if source:
            clauses.append("source = :source")
            params["source"] = source
        if status:
            clauses.append("status = :status")
            params["status"] = status
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        total = await self._scalar(
            f"SELECT COUNT(*) FROM crm.inbound_events {where}", params
        )
        rows = await self._rows(
            f"""
            SELECT event_id, source, event_type, entity_type, entity_id, status, attempts, error, received_at, processed_at
            FROM crm.inbound_events {where}
            ORDER BY received_at DESC OFFSET :offset ROWS FETCH NEXT :limit ROWS ONLY
            """,
            params,
        )
        return rows, int(total)

    async def get_inbound_event(self, event_id: str) -> dict[str, Any] | None:
        rows = await self._rows(
            """
            SELECT event_id, source, event_type, entity_type, entity_id, dedupe_key, status, attempts, error,
                   received_at, processed_at, payload_json
            FROM crm.inbound_events WHERE event_id = :event_id
            """,
            {"event_id": event_id},
        )
        return rows[0] if rows else None

    async def inbound_health(self) -> list[dict[str, Any]]:
        """Last 24 hours of webhooks per source and status, with the newest arrival."""
        return await self._rows(
            """
            SELECT source, status, COUNT(*) AS n, MAX(received_at) AS last_received_at
            FROM crm.inbound_events WHERE received_at >= DATEADD(hour, -24, SYSUTCDATETIME())
            GROUP BY source, status
            """
        )
