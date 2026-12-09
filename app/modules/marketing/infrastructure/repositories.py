"""Raw T-SQL access to the marketing tables (``crm.marketing_contacts``, ``_signals``, ``_runs``,
``_templates``) and the step guard of the marketing automations (``crm.workflow_steps`` rows of
``crm-mkt-*`` workflows). Every write commits its own unit of work. Never reads sales tables:
what marketing knows about a lead arrives in ``sales.*`` events.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.sql.elements import TextClause
from sqlmodel.ext.asyncio.session import AsyncSession


def _row(result) -> dict[str, Any] | None:
    row = result.mappings().first()
    return dict(row) if row else None


class MarketingRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _execute(self, sql: str | TextClause, params: dict[str, Any] | None = None):
        statement = text(sql) if isinstance(sql, str) else sql
        return await self._session.execute(statement, params or {})

    # ------------------------------------------------------------------ step guard (automation rows)

    async def begin_step(self, workflow_id: str, step_key: str, action: str) -> dict[str, Any] | None:
        """Claim a step. Returns the finished row if it already succeeded/skipped (do nothing)."""
        row = _row(
            await self._execute(
                """
                SELECT status, provider_reference FROM crm.workflow_steps WITH (UPDLOCK, HOLDLOCK)
                WHERE workflow_id = :workflow_id AND step_key = :step_key
                """,
                {"workflow_id": workflow_id, "step_key": step_key},
            )
        )
        if row and row["status"] in ("succeeded", "skipped"):
            await self._session.commit()
            return row
        if row:
            await self._execute(
                "UPDATE crm.workflow_steps SET attempts = attempts + 1 WHERE workflow_id = :w AND step_key = :k",
                {"w": workflow_id, "k": step_key},
            )
        else:
            await self._execute(
                """
                INSERT INTO crm.workflow_steps (workflow_id, step_key, action, attempts)
                VALUES (:workflow_id, :step_key, :action, 1)
                """,
                {"workflow_id": workflow_id, "step_key": step_key, "action": action},
            )
        await self._session.commit()
        return None

    async def finish_step(
        self,
        workflow_id: str,
        step_key: str,
        *,
        status: str,
        provider_reference: str | None = None,
        detail: str | None = None,
        error: str | None = None,
    ) -> None:
        await self._execute(
            """
            UPDATE crm.workflow_steps
            SET status = :status, provider_reference = :ref, detail = :detail, error = :error,
                executed_at = SYSUTCDATETIME()
            WHERE workflow_id = :workflow_id AND step_key = :step_key
            """,
            {
                "workflow_id": workflow_id,
                "step_key": step_key,
                "status": status,
                "ref": provider_reference and provider_reference[:200],
                "detail": detail and detail[:1000],
                "error": error and error[:1000],
            },
        )
        await self._session.commit()

    # ------------------------------------------------------------------ contacts, intent, runs, templates

    async def upsert_marketing_contact(
        self,
        *,
        email_key: str,
        email: str,
        tags: list[str] | None = None,
        full_name: str | None = None,
        company: str | None = None,
        lead_id: str | None = None,
        fields: dict[str, Any] | None = None,
    ) -> list[str]:
        """Add ``tags`` (union, order kept) and fill missing details; returns the contact's tags."""
        row = _row(
            await self._execute(
                "SELECT tags_json, fields_json FROM crm.marketing_contacts WITH (UPDLOCK, HOLDLOCK) WHERE email_key = :k",
                {"k": email_key},
            )
        )
        current: list[str] = []
        merged_fields: dict[str, Any] = {}
        if row:
            try:
                current = [str(t) for t in json.loads(row["tags_json"] or "[]")]
            except ValueError:
                current = []
            try:
                merged_fields = dict(json.loads(row["fields_json"] or "{}"))
            except (ValueError, TypeError):
                merged_fields = {}
        merged = list(dict.fromkeys([*current, *(t for t in (tags or []) if t)]))
        merged_fields.update({k: v for k, v in (fields or {}).items() if v not in (None, "")})
        params = {
            "k": email_key,
            "email": email.strip()[:320],
            "tags": json.dumps(merged, ensure_ascii=False),
            "fields": json.dumps(merged_fields, ensure_ascii=False) if merged_fields else None,
            "name": (full_name or "")[:200] or None,
            "company": (company or "")[:200] or None,
            "lead_id": str(lead_id) if lead_id else None,
        }
        if row:
            await self._execute(
                """
                UPDATE crm.marketing_contacts SET tags_json = :tags, fields_json = COALESCE(:fields, fields_json),
                  full_name = COALESCE(:name, full_name), company = COALESCE(:company, company),
                  lead_id = COALESCE(:lead_id, lead_id), updated_at = SYSUTCDATETIME()
                WHERE email_key = :k
                """,
                params,
            )
        else:
            await self._execute(
                """
                INSERT INTO crm.marketing_contacts (email_key, email, full_name, company, lead_id, tags_json, fields_json)
                VALUES (:k, :email, :name, :company, :lead_id, :tags, :fields)
                """,
                params,
            )
        await self._session.commit()
        return merged

    async def get_marketing_contact(self, email_key: str) -> dict[str, Any] | None:
        row = _row(await self._execute("SELECT * FROM crm.marketing_contacts WHERE email_key = :k", {"k": email_key}))
        if row:
            try:
                row["tags"] = [str(t) for t in json.loads(row.get("tags_json") or "[]")]
            except ValueError:
                row["tags"] = []
            try:
                row["fields"] = dict(json.loads(row.get("fields_json") or "{}"))
            except (ValueError, TypeError):
                row["fields"] = {}
        return row

    async def mark_marketing_email(self, email_key: str, at: datetime) -> None:
        await self._execute(
            "UPDATE crm.marketing_contacts SET last_marketing_email_at = :at, updated_at = SYSUTCDATETIME() WHERE email_key = :k",
            {"k": email_key, "at": at},
        )
        await self._session.commit()

    async def mark_intent_alert(self, email_key: str, at: datetime) -> None:
        await self._execute(
            "UPDATE crm.marketing_contacts SET intent_alerted_at = :at, updated_at = SYSUTCDATETIME() WHERE email_key = :k",
            {"k": email_key, "at": at},
        )
        await self._session.commit()

    async def record_signal(
        self, *, email_key: str, signal: str, points: int, ksa_day: Any, detail: str | None = None
    ) -> bool:
        """True when the signal is new for this contact today (it then counts towards the score)."""
        result = await self._execute(
            """
            SET NOCOUNT ON;
            IF NOT EXISTS (SELECT 1 FROM crm.marketing_signals WITH (UPDLOCK, HOLDLOCK)
                           WHERE email_key = :k AND signal = :s AND ksa_day = :d)
            BEGIN
              INSERT INTO crm.marketing_signals (email_key, signal, points, ksa_day, detail)
              VALUES (:k, :s, :p, :d, :detail);
              SELECT CAST(1 AS BIT) AS created;
            END
            ELSE SELECT CAST(0 AS BIT) AS created;
            """,
            {"k": email_key, "s": signal[:60], "p": int(points), "d": ksa_day, "detail": (detail or "")[:300] or None},
        )
        created = bool(result.scalar_one())
        await self._session.commit()
        return created

    async def intent_score(self, email_key: str, since: datetime) -> int:
        result = await self._execute(
            "SELECT COALESCE(SUM(points), 0) FROM crm.marketing_signals WHERE email_key = :k AND created_at >= :since",
            {"k": email_key, "since": since},
        )
        return int(result.scalar_one() or 0)

    async def upsert_marketing_run(
        self,
        workflow_id: str,
        *,
        automation: str,
        email_key: str,
        lead_id: str | None = None,
        status: str = "running",
        current_step: str | None = None,
        detail: str | None = None,
    ) -> None:
        await self._execute(
            """
            MERGE crm.marketing_runs WITH (HOLDLOCK) AS target
            USING (SELECT :workflow_id AS workflow_id) AS source ON target.workflow_id = source.workflow_id
            WHEN MATCHED THEN UPDATE SET
              lead_id = COALESCE(:lead_id, target.lead_id), status = :status,
              current_step = COALESCE(:step, target.current_step), detail = COALESCE(:detail, target.detail),
              updated_at = SYSUTCDATETIME()
            WHEN NOT MATCHED THEN INSERT (workflow_id, automation, email_key, lead_id, status, current_step, detail)
              VALUES (:workflow_id, :automation, :email_key, :lead_id, :status, :step, :detail);
            """,
            {
                "workflow_id": workflow_id,
                "automation": automation,
                "email_key": email_key,
                "lead_id": str(lead_id) if lead_id else None,
                "status": status,
                "step": current_step,
                "detail": (detail or "")[:300] or None,
            },
        )
        await self._session.commit()

    async def list_marketing_runs(
        self, *, automation: str | None = None, status: str | None = None, email_key: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        result = await self._execute(
            """
            SELECT TOP (:limit) r.*, c.email, c.company FROM crm.marketing_runs r
            LEFT JOIN crm.marketing_contacts c ON c.email_key = r.email_key
            WHERE (:automation IS NULL OR r.automation = :automation) AND (:status IS NULL OR r.status = :status)
              AND (:email_key IS NULL OR r.email_key = :email_key)
            ORDER BY r.updated_at DESC
            """,
            {"limit": limit, "automation": automation, "status": status, "email_key": email_key},
        )
        return [dict(row) for row in result.mappings().all()]

    async def ready_template(self, keys: list[str]) -> dict[str, Any] | None:
        """The first of ``keys`` whose copy is ready (most specific variant first)."""
        if not keys:
            return None
        names = {f"t{i}": key for i, key in enumerate(keys)}
        result = await self._execute(
            f"""
            SELECT * FROM crm.marketing_templates
            WHERE ready = 1 AND template_key IN ({", ".join(":" + k for k in names)})
            """,
            names,
        )
        rows = {row["template_key"]: dict(row) for row in result.mappings().all()}
        for key in keys:
            if key in rows:
                row = rows[key]
                try:
                    row["lines"] = [str(line) for line in json.loads(row.get("lines_json") or "[]")]
                except ValueError:
                    row["lines"] = []
                return row
        return None

    async def list_marketing_templates(self) -> list[dict[str, Any]]:
        result = await self._execute("SELECT * FROM crm.marketing_templates ORDER BY template_key")
        return [dict(row) for row in result.mappings().all()]

    async def upsert_marketing_template(
        self,
        *,
        key: str,
        subject: str,
        lines: list[str],
        heading: str | None = None,
        button_label: str | None = None,
        button_url: str | None = None,
        ready: bool = False,
        updated_by: str | None = None,
    ) -> None:
        await self._execute(
            """
            MERGE crm.marketing_templates WITH (HOLDLOCK) AS target
            USING (SELECT :k AS template_key) AS source ON target.template_key = source.template_key
            WHEN MATCHED THEN UPDATE SET subject = :subject, heading = :heading, lines_json = :lines,
              button_label = :label, button_url = :url, ready = :ready, updated_by = :by, updated_at = SYSUTCDATETIME()
            WHEN NOT MATCHED THEN INSERT (template_key, subject, heading, lines_json, button_label, button_url, ready, updated_by)
              VALUES (:k, :subject, :heading, :lines, :label, :url, :ready, :by);
            """,
            {
                "k": key[:80],
                "subject": subject[:200],
                "heading": (heading or "")[:200] or None,
                "lines": json.dumps(lines, ensure_ascii=False),
                "label": (button_label or "")[:80] or None,
                "url": (button_url or "")[:500] or None,
                "ready": 1 if ready else 0,
                "by": (updated_by or "")[:120] or None,
            },
        )
        await self._session.commit()
