"""Read-only T-SQL behind the B2B operations dashboard (stats, filtered lists, feeds).

Two classes on purpose: ``SalesDashboardQueries`` reads the journey tables (leads, executions,
steps, tags, inbound events) and ``MarketingDashboardQueries`` the marketing tables (contacts,
signals, runs). In b2b_backend they live in the ``sales`` and ``marketing`` modules respectively,
so keep them free of each other's tables.

Dates: every range is a :class:`DayRange` of KSA days; buckets use ``DATEADD(hour, 3, ...)``.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlmodel.ext.asyncio.session import AsyncSession

from app.modules.marketing.domain.dashboard import DayRange

KSA_DAY = "CAST(DATEADD(hour, 3, {col}) AS date)"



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


class MarketingDashboardQueries(_Base):
    async def list_contacts(
        self,
        *,
        limit: int,
        offset: int,
        since: datetime,
        q: str | None = None,
        tag: str | None = None,
        min_score: int | None = None,
        sort: str = "updated",
    ) -> tuple[list[dict[str, Any]], int]:
        clauses: list[str] = []
        params: dict[str, Any] = {"limit": limit, "offset": offset, "since": since}
        if q:
            clauses.append(
                "(c.email LIKE :q OR c.full_name LIKE :q OR c.company LIKE :q)"
            )
            params["q"] = _like(q.strip())
        if tag:
            clauses.append(
                "EXISTS (SELECT 1 FROM OPENJSON(c.tags_json) j WHERE j.value = :tag)"
            )
            params["tag"] = tag
        if min_score is not None:
            clauses.append("ISNULL(s.score, 0) >= :min_score")
            params["min_score"] = min_score
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        order = (
            "ISNULL(s.score, 0) DESC, c.updated_at DESC"
            if sort == "score"
            else "c.updated_at DESC"
        )
        base = f"""
            FROM crm.marketing_contacts c
            OUTER APPLY (
                SELECT SUM(points) AS score, MAX(created_at) AS last_signal_at
                FROM crm.marketing_signals WHERE email_key = c.email_key AND created_at >= :since
            ) s
            {where}
        """
        total = await self._scalar(f"SELECT COUNT(*) {base}", params)
        rows = await self._rows(
            f"""
            SELECT c.email, c.full_name, c.company, c.lead_id, c.tags_json, c.last_marketing_email_at,
                   c.intent_alerted_at, c.created_at, c.updated_at, ISNULL(s.score, 0) AS intent_score, s.last_signal_at
            {base}
            ORDER BY {order} OFFSET :offset ROWS FETCH NEXT :limit ROWS ONLY
            """,
            params,
        )
        return rows, int(total)

    async def signals_daily(self, start: date, end: date) -> list[dict[str, Any]]:
        return await self._rows(
            """
            SELECT ksa_day AS day, signal AS [key], COUNT(*) AS n, SUM(points) AS points
            FROM crm.marketing_signals WHERE ksa_day BETWEEN :start AND :end
            GROUP BY ksa_day, signal
            """,
            {"start": start, "end": end},
        )

    async def hot_contacts(self, *, since: datetime, threshold: int) -> int:
        return int(
            await self._scalar(
                """
                SELECT COUNT(*) FROM (
                    SELECT email_key FROM crm.marketing_signals WHERE created_at >= :since
                    GROUP BY email_key HAVING SUM(points) >= :threshold
                ) hot
                """,
                {"since": since, "threshold": threshold},
            )
        )

    async def tag_counts(self) -> list[dict[str, Any]]:
        return await self._rows(
            """
            SELECT j.value AS tag, COUNT(*) AS n
            FROM crm.marketing_contacts c CROSS APPLY OPENJSON(c.tags_json) j
            WHERE ISJSON(c.tags_json) = 1
            GROUP BY j.value
            """
        )

    async def contact_total(self) -> int:
        return int(await self._scalar("SELECT COUNT(*) FROM crm.marketing_contacts"))

    async def list_runs(
        self,
        *,
        limit: int,
        offset: int,
        automation: str | None = None,
        status: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        params = {
            "limit": limit,
            "offset": offset,
            "automation": automation,
            "status": status,
        }
        where = "WHERE (:automation IS NULL OR r.automation = :automation) AND (:status IS NULL OR r.status = :status)"
        total = await self._scalar(
            f"SELECT COUNT(*) FROM crm.marketing_runs r {where}", params
        )
        rows = await self._rows(
            f"""
            SELECT r.workflow_id, r.automation, r.lead_id, r.status, r.current_step, r.detail, r.started_at, r.updated_at,
                   c.email, c.company
            FROM crm.marketing_runs r LEFT JOIN crm.marketing_contacts c ON c.email_key = r.email_key
            {where}
            ORDER BY r.updated_at DESC OFFSET :offset ROWS FETCH NEXT :limit ROWS ONLY
            """,
            params,
        )
        return rows, int(total)

    async def run_counts(self, rng: DayRange) -> list[dict[str, Any]]:
        return await self._rows(
            """
            SELECT automation, status, COUNT(*) AS n FROM crm.marketing_runs
            WHERE started_at >= :start AND started_at < :end GROUP BY automation, status
            """,
            {"start": rng.start_utc, "end": rng.end_utc},
        )


def since_window(days: int, *, now: datetime | None = None) -> datetime:
    """Naive UTC ``now - days`` (the DB stores naive UTC)."""
    now = now or datetime.now(UTC)
    if now.tzinfo is not None:
        now = now.astimezone(UTC).replace(tzinfo=None)
    return now - timedelta(days=days)
