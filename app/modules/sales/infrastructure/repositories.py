"""Raw T-SQL access to the ``crm`` schema. Every write commits its own unit of work."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.sql.elements import TextClause
from sqlmodel.ext.asyncio.session import AsyncSession

from app.modules.sales.domain.models import BookingLead

LEAD_COLUMNS = (
    "lead_id, idempotency_key, source, status, company, full_name, email, phone, employees_band, "
    "sales_employees, country_code, country_name, website, utm_source, utm_medium, utm_campaign, "
    "utm_content, utm_term, gclid, fbclid, referrer, landing_path, bitrix_lead_id, bitrix_deal_id, "
    "assigned_user_id, stage, workflow_id, created_at, updated_at, payload_json, bitrix_status_id"
)


def _row(result) -> dict[str, Any] | None:
    row = result.mappings().first()
    return dict(row) if row else None


class CrmRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _execute(self, sql: str | TextClause, params: dict[str, Any] | None = None):
        statement = text(sql) if isinstance(sql, str) else sql
        return await self._session.execute(statement, params or {})

    # ------------------------------------------------------------------ leads

    async def create_lead(
        self, lead: BookingLead, *, idempotency_key: str | None, payload: dict[str, Any]
    ) -> tuple[dict[str, Any], bool]:
        """Insert once per idempotency key. Returns (row, created)."""
        if idempotency_key:
            existing = _row(
                await self._execute(
                    f"SELECT {LEAD_COLUMNS} FROM crm.leads WITH (UPDLOCK, HOLDLOCK) WHERE idempotency_key = :key",
                    {"key": idempotency_key},
                )
            )
            if existing:
                await self._session.commit()
                return existing, False
        try:
            return await self._insert_lead(lead, idempotency_key=idempotency_key, payload=payload), True
        except IntegrityError:
            await self._session.rollback()
            existing = _row(
                await self._execute(
                    f"SELECT {LEAD_COLUMNS} FROM crm.leads WHERE idempotency_key = :key", {"key": idempotency_key}
                )
            )
            if existing is None:
                raise
            return existing, False

    async def _insert_lead(
        self, lead: BookingLead, *, idempotency_key: str | None, payload: dict[str, Any]
    ) -> dict[str, Any]:
        attribution = asdict(lead.attribution)
        row = _row(
            await self._execute(
                f"""
                INSERT INTO crm.leads (
                  idempotency_key, source, company, full_name, email, phone, employees_band, sales_employees,
                  country_code, country_name, website, utm_source, utm_medium, utm_campaign, utm_content,
                  utm_term, gclid, fbclid, referrer, landing_path, payload_json
                )
                OUTPUT {", ".join("inserted." + c.strip() for c in LEAD_COLUMNS.split(","))}
                VALUES (
                  :idempotency_key, :source, :company, :full_name, :email, :phone, :employees_band,
                  :sales_employees, :country_code, :country_name, :website, :utm_source, :utm_medium,
                  :utm_campaign, :utm_content, :utm_term, :gclid, :fbclid, :referrer, :landing_path, :payload_json
                )
                """,
                {
                    "idempotency_key": idempotency_key,
                    "source": lead.source,
                    "company": lead.company,
                    "full_name": lead.full_name,
                    "email": lead.email,
                    "phone": lead.phone,
                    "employees_band": lead.employees_band,
                    "sales_employees": lead.sales_employees,
                    "country_code": lead.country_code,
                    "country_name": lead.country_name,
                    "website": lead.website,
                    **attribution,
                    "payload_json": json.dumps(payload, ensure_ascii=False),
                },
            )
        )
        await self._session.commit()
        assert row is not None
        return row

    async def adopt_bitrix_lead(self, bitrix_lead_id: int, values: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Create the local row for a lead that was born in Bitrix (manual entry or form fallback)."""
        existing = _row(
            await self._execute(
                f"SELECT {LEAD_COLUMNS} FROM crm.leads WITH (UPDLOCK, HOLDLOCK) WHERE bitrix_lead_id = :bid",
                {"bid": bitrix_lead_id},
            )
        )
        if existing:
            await self._session.commit()
            return existing, False
        row = _row(
            await self._execute(
                f"""
                INSERT INTO crm.leads (source, status, company, full_name, email, phone, country_code, bitrix_lead_id,
                                       assigned_user_id, utm_source, utm_medium, utm_campaign)
                OUTPUT {", ".join("inserted." + c.strip() for c in LEAD_COLUMNS.split(","))}
                VALUES (:source, N'running', :company, :full_name, :email, :phone, :country_code, :bid,
                        :assigned_user_id, :utm_source, :utm_medium, :utm_campaign)
                """,
                {
                    "source": values.get("source", "bitrix"),
                    "company": values.get("company"),
                    "full_name": values.get("full_name"),
                    "email": values.get("email"),
                    "phone": values.get("phone"),
                    "country_code": values.get("country_code"),
                    "bid": bitrix_lead_id,
                    "assigned_user_id": values.get("assigned_user_id"),
                    "utm_source": values.get("utm_source"),
                    "utm_medium": values.get("utm_medium"),
                    "utm_campaign": values.get("utm_campaign"),
                },
            )
        )
        await self._session.commit()
        assert row is not None
        return row, True

    async def get_lead(self, lead_id: str | UUID) -> dict[str, Any] | None:
        return _row(await self._execute(f"SELECT {LEAD_COLUMNS} FROM crm.leads WHERE lead_id = :id", {"id": str(lead_id)}))

    async def get_lead_by_bitrix(self, bitrix_lead_id: int) -> dict[str, Any] | None:
        return _row(
            await self._execute(f"SELECT {LEAD_COLUMNS} FROM crm.leads WHERE bitrix_lead_id = :bid", {"bid": bitrix_lead_id})
        )

    async def find_recent_lead(self, *, email: str | None, phone: str | None, hours: int = 24) -> dict[str, Any] | None:
        """Our own lead with the same email or phone from the last ``hours`` (fallback de-duplication)."""
        if not email and not phone:
            return None
        return _row(
            await self._execute(
                f"""
                SELECT TOP (1) {LEAD_COLUMNS} FROM crm.leads
                WHERE created_at > DATEADD(hour, -:hours, SYSUTCDATETIME()) AND status <> N'deleted'
                  AND source IN (N'booking_form', N'direct_form')
                  AND ((:email IS NOT NULL AND email = :email) OR (:phone IS NOT NULL AND phone = :phone))
                ORDER BY created_at DESC
                """,
                {"email": email, "phone": phone, "hours": hours},
            )
        )

    async def find_lead_by_email(self, email: str) -> dict[str, Any] | None:
        """Our most recent lead with this email (any source, any age)."""
        return _row(
            await self._execute(
                f"SELECT TOP (1) {LEAD_COLUMNS} FROM crm.leads WHERE email = :email ORDER BY created_at DESC",
                {"email": email.strip()},
            )
        )

    async def get_lead_by_deal(self, bitrix_deal_id: int) -> dict[str, Any] | None:
        return _row(
            await self._execute(
                f"SELECT TOP (1) {LEAD_COLUMNS} FROM crm.leads WHERE bitrix_deal_id = :did ORDER BY created_at DESC",
                {"did": bitrix_deal_id},
            )
        )

    async def inbound_event_counts(self, *, days: int = 7) -> dict[str, int]:
        """Bitrix outbound-webhook events received per event type (ONCRMLEADUPDATE …) lately."""
        result = await self._execute(
            """
            SELECT UPPER(event_type) AS event_type, COUNT(*) AS n FROM crm.inbound_events
            WHERE source = N'bitrix24' AND received_at >= DATEADD(day, -:days, SYSUTCDATETIME())
            GROUP BY UPPER(event_type)
            """,
            {"days": days},
        )
        return {str(row["event_type"]): int(row["n"]) for row in result.mappings().all()}

    async def update_lead(self, lead_id: str | UUID, **values: Any) -> None:
        allowed = {
            "status", "stage", "bitrix_lead_id", "bitrix_deal_id", "assigned_user_id", "workflow_id",
            # contact details edited in the CRM (application/lead_sync.py)
            "full_name", "email", "phone", "company",
            "bitrix_status_id",  # the exact CRM status, for the admin board
        }
        sets = [f"{key} = :{key}" for key in values if key in allowed]
        if not sets:
            return
        await self._execute(
            f"UPDATE crm.leads SET {', '.join(sets)}, updated_at = SYSUTCDATETIME() WHERE lead_id = :lead_id",
            {**{k: v for k, v in values.items() if k in allowed}, "lead_id": str(lead_id)},
        )
        await self._session.commit()

    async def leads_pending_start(self, *, older_than_seconds: int, limit: int = 50) -> list[dict[str, Any]]:
        result = await self._execute(
            f"""
            SELECT TOP (:limit) {LEAD_COLUMNS} FROM crm.leads
            WHERE status = N'pending_start' AND created_at < DATEADD(second, -:age, SYSUTCDATETIME())
            ORDER BY created_at
            """,
            {"limit": limit, "age": older_than_seconds},
        )
        return [dict(row) for row in result.mappings().all()]

    async def leads_to_sweep(self, *, limit: int = 1000) -> list[dict[str, Any]]:
        """Leads still in the CRM as far as we know (have a Bitrix id, not deleted), newest first."""
        result = await self._execute(
            f"""
            SELECT TOP (:limit) {LEAD_COLUMNS} FROM crm.leads
            WHERE bitrix_lead_id IS NOT NULL AND status <> N'deleted'
            ORDER BY created_at DESC
            """,
            {"limit": limit},
        )
        return [dict(row) for row in result.mappings().all()]

    async def list_leads(self, *, limit: int, offset: int, stage: str | None = None) -> tuple[list[dict[str, Any]], int]:
        where = "WHERE status <> N'deleted'" + (" AND stage = :stage" if stage else "")
        params: dict[str, Any] = {"limit": limit, "offset": offset, "stage": stage}
        total = (await self._execute(f"SELECT COUNT(*) FROM crm.leads {where}", params)).scalar_one()
        result = await self._execute(
            f"""
            SELECT {LEAD_COLUMNS} FROM crm.leads {where}
            ORDER BY created_at DESC OFFSET :offset ROWS FETCH NEXT :limit ROWS ONLY
            """,
            params,
        )
        return [dict(row) for row in result.mappings().all()], int(total)

    # ------------------------------------------------------------------ inbound events

    async def record_event(
        self,
        *,
        source: str,
        event_type: str,
        entity_type: str,
        entity_id: int,
        dedupe_key: str,
        payload: dict[str, Any],
    ) -> str | None:
        """Insert the event; None when this dedupe key was already received."""
        try:
            result = await self._execute(
                """
                INSERT INTO crm.inbound_events (source, event_type, entity_type, entity_id, dedupe_key, payload_json)
                OUTPUT inserted.event_id
                SELECT :source, :event_type, :entity_type, :entity_id, :dedupe_key, :payload_json
                WHERE NOT EXISTS (
                  SELECT 1 FROM crm.inbound_events WITH (UPDLOCK, HOLDLOCK) WHERE dedupe_key = :dedupe_key
                );
                """,
                {
                    "source": source,
                    "event_type": event_type,
                    "entity_type": entity_type,
                    "entity_id": entity_id,
                    "dedupe_key": dedupe_key,
                    "payload_json": json.dumps(payload, ensure_ascii=False)[:60000],
                },
            )
            row = _row(result)
            await self._session.commit()
        except IntegrityError:  # a concurrent delivery of the same event won the race
            await self._session.rollback()
            return None
        return str(row["event_id"]) if row else None

    async def mark_event(self, event_id: str, status: str, error: str | None = None) -> None:
        await self._execute(
            """
            UPDATE crm.inbound_events
            SET status = :status, error = :error, attempts = attempts + 1,
                processed_at = CASE WHEN :status IN (N'signalled', N'ignored') THEN SYSUTCDATETIME() ELSE processed_at END
            WHERE event_id = :event_id
            """,
            {"event_id": event_id, "status": status, "error": (error or None) and error[:1000]},
        )
        await self._session.commit()

    async def replay_event(self, event_id: str) -> bool:
        """Queue a CRM webhook for another run: the reconcile loop re-routes it within a minute or two.

        ActiveCampaign signals are never replayed (they would create a second task for the rep).
        """
        result = await self._execute(
            """
            UPDATE crm.inbound_events
            SET status = N'received', attempts = 0, error = NULL, processed_at = NULL,
                received_at = DATEADD(second, -61, SYSUTCDATETIME())
            WHERE event_id = :event_id AND source <> N'activecampaign'
            """,
            {"event_id": event_id},
        )
        await self._session.commit()
        return bool(result.rowcount)

    async def events_to_retry(self, *, max_attempts: int = 10, limit: int = 100) -> list[dict[str, Any]]:
        result = await self._execute(
            """
            SELECT TOP (:limit) event_id, event_type, entity_type, entity_id, attempts
            FROM crm.inbound_events
            WHERE status IN (N'received', N'failed') AND attempts < :max_attempts
              AND source <> N'activecampaign'  -- CRM webhooks (bitrix24, …); AC signals are not replayed
              AND received_at < DATEADD(second, -60, SYSUTCDATETIME())
            ORDER BY received_at
            """,
            {"limit": limit, "max_attempts": max_attempts},
        )
        return [dict(row) for row in result.mappings().all()]

    # ------------------------------------------------------------------ executions + steps

    async def upsert_execution(
        self,
        workflow_id: str,
        *,
        kind: str,
        lead_id: str | None = None,
        bitrix_entity_id: int | None = None,
        stage: str | None = None,
        bitrix_stage_id: str | None = None,
        current_step: str | None = None,
        status: str = "running",
        next_run_at: datetime | None = None,
    ) -> None:
        await self._execute(
            """
            MERGE crm.workflow_executions WITH (HOLDLOCK) AS target
            USING (SELECT :workflow_id AS workflow_id) AS source ON target.workflow_id = source.workflow_id
            WHEN MATCHED THEN UPDATE SET
              lead_id = COALESCE(:lead_id, target.lead_id),
              bitrix_entity_id = COALESCE(:bitrix_entity_id, target.bitrix_entity_id),
              stage = COALESCE(:stage, target.stage),
              bitrix_stage_id = COALESCE(:bitrix_stage_id, target.bitrix_stage_id),
              current_step = COALESCE(:current_step, target.current_step),
              status = :status, next_run_at = :next_run_at, updated_at = SYSUTCDATETIME()
            WHEN NOT MATCHED THEN INSERT
              (workflow_id, kind, lead_id, bitrix_entity_id, stage, bitrix_stage_id, current_step, status, next_run_at)
              VALUES (:workflow_id, :kind, :lead_id, :bitrix_entity_id, :stage, :bitrix_stage_id, :current_step,
                      :status, :next_run_at);
            """,
            {
                "workflow_id": workflow_id,
                "kind": kind,
                "lead_id": lead_id,
                "bitrix_entity_id": bitrix_entity_id,
                "stage": stage,
                "bitrix_stage_id": bitrix_stage_id,
                "current_step": current_step,
                "status": status,
                "next_run_at": next_run_at,
            },
        )
        await self._session.commit()

    async def get_execution(self, workflow_id: str) -> dict[str, Any] | None:
        return _row(
            await self._execute("SELECT * FROM crm.workflow_executions WHERE workflow_id = :id", {"id": workflow_id})
        )

    async def executions_for_lead(self, lead_id: str, bitrix_deal_id: int | None) -> list[dict[str, Any]]:
        result = await self._execute(
            """
            SELECT * FROM crm.workflow_executions
            WHERE lead_id = :lead_id OR (kind = N'deal' AND bitrix_entity_id = :deal_id)
            ORDER BY started_at
            """,
            {"lead_id": lead_id, "deal_id": bitrix_deal_id},
        )
        return [dict(row) for row in result.mappings().all()]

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

    async def list_steps(self, workflow_ids: list[str]) -> list[dict[str, Any]]:
        if not workflow_ids:
            return []
        names = {f"w{i}": value for i, value in enumerate(workflow_ids)}
        result = await self._execute(
            f"""
            SELECT workflow_id, step_key, action, status, attempts, provider_reference, detail, error,
                   created_at, executed_at
            FROM crm.workflow_steps WHERE workflow_id IN ({", ".join(":" + key for key in names)})
            ORDER BY created_at
            """,
            names,
        )
        return [dict(row) for row in result.mappings().all()]

    async def journey_steps(self, lead_id: str, bitrix_deal_id: int | None) -> list[dict[str, Any]]:
        """Messages sent by the customer's editable journeys (``crm.journey_runs``)."""
        result = await self._execute(
            """
            SELECT s.workflow_id, s.step_key, s.action, s.status, s.attempts, s.provider_reference, s.detail, s.error,
                   s.created_at, s.executed_at
            FROM crm.journey_runs r JOIN crm.workflow_steps s ON s.workflow_id = r.workflow_id
            WHERE r.lead_id = :lead_id OR (r.lead_id IS NULL AND r.bitrix_deal_id = :deal_id)
            ORDER BY s.created_at
            """,
            {"lead_id": lead_id, "deal_id": bitrix_deal_id},
        )
        return [dict(row) for row in result.mappings().all()]

    async def meeting_notice_steps(self, lead_id: str) -> list[dict[str, Any]]:
        """Messages about a cancelled or re-linked meeting: they run outside the journey
        (workflows/meeting_notice_workflow.py) and would be missing from the lead's history."""
        result = await self._execute(
            """
            SELECT s.workflow_id, s.step_key, s.action, s.status, s.attempts, s.provider_reference, s.detail, s.error,
                   s.created_at, s.executed_at
            FROM crm.meetings m
            JOIN crm.workflow_steps s ON s.workflow_id LIKE N'crm-meeting-' + m.meeting_id + N'-%'
            WHERE m.lead_id = :lead_id
            ORDER BY s.created_at
            """,
            {"lead_id": lead_id},
        )
        return [dict(row) for row in result.mappings().all()]

    # ------------------------------------------------------------------ stage map + cursor

    async def stage_map(self, entity_type: str) -> dict[str, str]:
        result = await self._execute(
            "SELECT bitrix_stage_id, semantic_key FROM crm.stage_map WHERE entity_type = :e",
            {"e": entity_type},
        )
        return {row["bitrix_stage_id"]: row["semantic_key"] for row in result.mappings().all()}

    async def list_stage_map(self) -> list[dict[str, Any]]:
        result = await self._execute(
            "SELECT * FROM crm.stage_map ORDER BY entity_type, category_id, sort_order, bitrix_stage_id"
        )
        return [dict(row) for row in result.mappings().all()]

    async def prune_stages(self, *, entity_type: str, category_id: int, keep: list[str]) -> int:
        """Forget stages the CRM no longer has (deleted there). Never called with an empty list."""
        if not keep:
            return 0
        names = {f"k{i}": value for i, value in enumerate(keep)}
        result = await self._execute(
            f"""
            DELETE FROM crm.stage_map
            WHERE entity_type = :e AND category_id = :cat AND bitrix_stage_id NOT IN ({", ".join(":" + k for k in names)})
            """,
            {"e": entity_type, "cat": category_id, **names},
        )
        await self._session.commit()
        return int(result.rowcount or 0)

    async def upsert_stage(
        self,
        *,
        entity_type: str,
        bitrix_stage_id: str,
        category_id: int,
        name: str,
        semantics: str | None,
        sort_order: int,
        guessed_key: str | None,
    ) -> None:
        """Refresh names and order; an existing semantic_key (admin-confirmed) is never overwritten."""
        await self._execute(
            """
            MERGE crm.stage_map WITH (HOLDLOCK) AS target
            USING (SELECT :e AS entity_type, :sid AS bitrix_stage_id) AS source
              ON target.entity_type = source.entity_type AND target.bitrix_stage_id = source.bitrix_stage_id
            WHEN MATCHED THEN UPDATE SET
              category_id = :cat, name = :name, semantics = :sem, sort_order = :sort,
              semantic_key = COALESCE(target.semantic_key, :key), updated_at = SYSUTCDATETIME()
            WHEN NOT MATCHED THEN INSERT (entity_type, bitrix_stage_id, category_id, name, semantics, sort_order, semantic_key)
              VALUES (:e, :sid, :cat, :name, :sem, :sort, :key);
            """,
            {
                "e": entity_type,
                "sid": bitrix_stage_id,
                "cat": category_id,
                "name": name,
                "sem": semantics,
                "sort": sort_order,
                "key": guessed_key,
            },
        )
        await self._session.commit()

    async def set_stage_key(self, *, entity_type: str, bitrix_stage_id: str, semantic_key: str | None) -> bool:
        result = await self._execute(
            """
            UPDATE crm.stage_map SET semantic_key = :key, updated_at = SYSUTCDATETIME()
            WHERE entity_type = :e AND bitrix_stage_id = :sid
            """,
            {"key": semantic_key, "e": entity_type, "sid": bitrix_stage_id},
        )
        await self._session.commit()
        return bool(result.rowcount)

    async def get_cursor(self, entity_type: str) -> datetime | None:
        row = _row(
            await self._execute("SELECT last_modified_at FROM crm.sync_cursor WHERE entity_type = :e", {"e": entity_type})
        )
        return row["last_modified_at"] if row else None

    async def set_cursor(self, entity_type: str, value: datetime) -> None:
        await self._execute(
            """
            MERGE crm.sync_cursor WITH (HOLDLOCK) AS target
            USING (SELECT :e AS entity_type) AS source ON target.entity_type = source.entity_type
            WHEN MATCHED THEN UPDATE SET last_modified_at = :v, updated_at = SYSUTCDATETIME()
            WHEN NOT MATCHED THEN INSERT (entity_type, last_modified_at) VALUES (:e, :v);
            """,
            {"e": entity_type, "v": value},
        )
        await self._session.commit()

    # ------------------------------------------------------------------ WhatsApp contacts

    async def record_whatsapp_send(
        self,
        *,
        phone: str,
        sendpulse_contact_id: str | None,
        lead_id: str | None,
        bitrix_lead_id: int | None,
        bitrix_deal_id: int | None,
        template: str,
        sent_at: datetime,
        watch_until: datetime,
    ) -> None:
        """Remember a send so the poller watches the contact for replies.

        A new contact starts with ``last_inbound_seen_at = sent_at``: messages from before our
        first send are history, not replies."""
        await self._execute(
            """
            MERGE crm.whatsapp_contacts WITH (HOLDLOCK) AS target
            USING (SELECT :phone AS phone) AS source ON target.phone = source.phone
            WHEN MATCHED THEN UPDATE SET
              sendpulse_contact_id = COALESCE(:cid, target.sendpulse_contact_id),
              lead_id = COALESCE(:lead, target.lead_id),
              bitrix_lead_id = COALESCE(:blead, target.bitrix_lead_id),
              bitrix_deal_id = COALESCE(:bdeal, target.bitrix_deal_id),
              last_template = :tpl,
              last_outbound_at = :at,
              last_inbound_seen_at = COALESCE(target.last_inbound_seen_at, :at),
              watch_until = CASE WHEN target.watch_until > :watch THEN target.watch_until ELSE :watch END,
              updated_at = SYSUTCDATETIME()
            WHEN NOT MATCHED THEN INSERT
              (phone, sendpulse_contact_id, lead_id, bitrix_lead_id, bitrix_deal_id, last_template,
               last_outbound_at, last_inbound_seen_at, watch_until)
              VALUES (:phone, :cid, :lead, :blead, :bdeal, :tpl, :at, :at, :watch);
            """,
            {
                "phone": phone,
                "cid": sendpulse_contact_id,
                "lead": lead_id,
                "blead": bitrix_lead_id,
                "bdeal": bitrix_deal_id,
                "tpl": template,
                "at": sent_at,
                "watch": watch_until,
            },
        )
        await self._session.commit()

    async def get_whatsapp_contact(self, phone: str) -> dict[str, Any] | None:
        return _row(await self._execute("SELECT * FROM crm.whatsapp_contacts WHERE phone = :p", {"p": phone}))

    async def watched_whatsapp_contacts(self, *, now: datetime, limit: int = 200) -> list[dict[str, Any]]:
        """Contacts still inside their watch window, least recently polled first."""
        result = await self._execute(
            """
            SELECT TOP (:limit) * FROM crm.whatsapp_contacts
            WHERE watch_until > :now AND sendpulse_contact_id IS NOT NULL
            ORDER BY COALESCE(last_polled_at, CAST('2000-01-01' AS DATETIME2)) ASC
            """,
            {"now": now, "limit": limit},
        )
        return [dict(row) for row in result.mappings().all()]

    async def mark_whatsapp_polled(
        self,
        phone: str,
        *,
        polled_at: datetime,
        last_inbound_seen_at: datetime | None = None,
        reply_text: str | None = None,
        new_replies: int = 0,
    ) -> None:
        await self._execute(
            """
            UPDATE crm.whatsapp_contacts SET
              last_polled_at = :polled,
              last_inbound_seen_at = COALESCE(:seen, last_inbound_seen_at),
              last_reply_text = COALESCE(:reply, last_reply_text),
              replies = replies + :n,
              updated_at = SYSUTCDATETIME()
            WHERE phone = :phone
            """,
            {"polled": polled_at, "seen": last_inbound_seen_at, "reply": reply_text, "n": new_replies, "phone": phone},
        )
        await self._session.commit()

    # ------------------------------------------------------------------ SA-* tags (matrix)

    async def add_tag(
        self,
        *,
        subject_key: str,
        tag: str,
        lead_id: str | None,
        bitrix_lead_id: int | None,
        bitrix_deal_id: int | None,
        email: str | None,
        phone: str | None,
        matrix_row: int | None,
    ) -> bool:
        """Idempotent; True when the tag is new for this lead/deal."""
        result = await self._execute(
            """
            SET NOCOUNT ON;
            IF NOT EXISTS (SELECT 1 FROM crm.lead_tags WITH (UPDLOCK, HOLDLOCK) WHERE subject_key = :s AND tag = :t)
            BEGIN
              INSERT INTO crm.lead_tags (subject_key, tag, lead_id, bitrix_lead_id, bitrix_deal_id, email, phone, matrix_row)
              VALUES (:s, :t, :lead_id, :bl, :bd, :email, :phone, :row);
              SELECT CAST(1 AS BIT) AS created;
            END
            ELSE SELECT CAST(0 AS BIT) AS created;
            """,
            {
                "s": subject_key,
                "t": tag,
                "lead_id": lead_id,
                "bl": bitrix_lead_id,
                "bd": bitrix_deal_id,
                "email": email,
                "phone": phone,
                "row": matrix_row,
            },
        )
        created = bool(result.scalar_one())
        await self._session.commit()
        return created

    async def remove_tag(self, *, subject_key: str, tag: str) -> bool:
        """Delete one tag of one lead/deal; True when a row was removed."""
        result = await self._execute(
            "DELETE FROM crm.lead_tags WHERE subject_key = :s AND tag = :t", {"s": subject_key, "t": tag}
        )
        await self._session.commit()
        return bool(result.rowcount)

    async def subject_has_tag(self, subject_key: str, tag: str) -> bool:
        result = await self._execute(
            "SELECT TOP (1) 1 FROM crm.lead_tags WHERE subject_key = :s AND tag = :t", {"s": subject_key, "t": tag})
        return result.first() is not None

    async def email_has_tag(self, email: str, tag: str) -> bool:
        """Any customer record with this email carries ``tag`` (e.g. SA-Unsubscribed)."""
        result = await self._execute(
            "SELECT TOP (1) 1 FROM crm.lead_tags WHERE tag = :t AND LOWER(email) = :e",
            {"t": tag, "e": email.strip().lower()},
        )
        return result.first() is not None

    async def unsubscribed_emails(self) -> list[str]:
        result = await self._execute(
            "SELECT DISTINCT LOWER(email) FROM crm.lead_tags WHERE tag = N'SA-Unsubscribed' AND email IS NOT NULL"
        )
        return [row[0] for row in result.all()]

    async def lead_contacts(self, *, after: datetime | None, limit: int = 500) -> list[dict[str, Any]]:
        """Leads with an email, oldest first, for the marketing contact snapshot."""
        result = await self._execute(
            """
            SELECT TOP (:limit) lead_id, email, full_name, company, bitrix_lead_id, bitrix_deal_id, created_at
            FROM crm.leads WHERE email IS NOT NULL AND status <> N'deleted' AND (:after IS NULL OR created_at > :after)
            ORDER BY created_at
            """,
            {"limit": limit, "after": after},
        )
        return [dict(row) for row in result.mappings().all()]

    async def tags_for(self, subject_key: str) -> list[str]:
        result = await self._execute(
            "SELECT tag FROM crm.lead_tags WHERE subject_key = :s ORDER BY created_at", {"s": subject_key}
        )
        return [row[0] for row in result.all()]

    async def tagged(self, tag: str, *, exclude: list[str] | None = None, limit: int = 5000) -> list[dict[str, Any]]:
        """Customers carrying ``tag`` (webinar audience), minus those carrying any ``exclude`` tag."""
        excluded = exclude or []
        base = """
            SELECT TOP (:limit) t.subject_key, t.lead_id, t.bitrix_lead_id, t.bitrix_deal_id, t.email, t.phone,
                   l.full_name, l.company
            FROM crm.lead_tags t
            LEFT JOIN crm.leads l ON l.lead_id = t.lead_id
            WHERE t.tag = :tag AND t.email IS NOT NULL
        """
        params: dict[str, Any] = {"tag": tag, "limit": limit}
        if excluded:
            statement = text(base + """
                AND NOT EXISTS (
                    SELECT 1 FROM crm.lead_tags x
                    WHERE x.subject_key = t.subject_key AND x.tag IN :exclude
                )
                ORDER BY t.created_at
            """).bindparams(bindparam("exclude", expanding=True))
            params["exclude"] = excluded
        else:
            statement = text(base + " ORDER BY t.created_at")
        result = await self._execute(statement, params)
        return [dict(row) for row in result.mappings().all()]

    # ------------------------------------------------------------------ landing-page forms

    async def insert_form_submission(
        self,
        *,
        form_key: str,
        external_id: str | None,
        payload: dict[str, Any],
        contact: dict[str, str | None],
        source_ip: str | None,
        user_agent: str | None,
        channel: str = "framer",
    ) -> tuple[dict[str, Any], bool]:
        """Store a submission once per (form, Framer submission id). Returns (row, created)."""
        if external_id:
            existing = _row(
                await self._execute(
                    "SELECT * FROM crm.form_submissions WITH (UPDLOCK, HOLDLOCK) WHERE form_key = :f AND external_id = :x",
                    {"f": form_key, "x": external_id},
                )
            )
            if existing:
                await self._session.commit()
                return existing, False
        row = _row(
            await self._execute(
                """
                INSERT INTO crm.form_submissions
                  (form_key, external_id, payload_json, full_name, email, phone, company, source_ip, user_agent, channel)
                OUTPUT inserted.*
                VALUES (:f, :x, :p, :name, :email, :phone, :company, :ip, :ua, :channel)
                """,
                {
                    "f": form_key,
                    "x": external_id,
                    "p": json.dumps(payload, ensure_ascii=False),
                    "name": contact.get("full_name"),
                    "email": contact.get("email"),
                    "phone": contact.get("phone"),
                    "company": contact.get("company"),
                    "ip": (source_ip or "")[:64] or None,
                    "ua": (user_agent or "")[:400] or None,
                    "channel": channel,
                },
            )
        )
        await self._session.commit()
        return row, True

    async def get_form_submission(self, submission_id: str) -> dict[str, Any] | None:
        return _row(
            await self._execute("SELECT * FROM crm.form_submissions WHERE submission_id = :id", {"id": str(submission_id)})
        )

    async def list_form_submissions(
        self, *, form_key: str | None, limit: int, offset: int
    ) -> tuple[list[dict[str, Any]], int]:
        if form_key:
            total_sql = "SELECT COUNT(*) FROM crm.form_submissions WHERE form_key = :f"
            rows_sql = """
                SELECT * FROM crm.form_submissions
                WHERE form_key = :f
                ORDER BY created_at DESC OFFSET :offset ROWS FETCH NEXT :limit ROWS ONLY
            """
            params: dict[str, Any] = {"f": form_key}
        else:
            total_sql = "SELECT COUNT(*) FROM crm.form_submissions"
            rows_sql = """
                SELECT * FROM crm.form_submissions
                ORDER BY created_at DESC OFFSET :offset ROWS FETCH NEXT :limit ROWS ONLY
            """
            params = {}
        total = (await self._execute(total_sql, params)).scalar_one()
        result = await self._execute(rows_sql, {**params, "offset": offset, "limit": limit})
        return [dict(row) for row in result.mappings().all()], int(total)

    async def form_submissions_to_notify(self, *, older_than_seconds: int, max_attempts: int, limit: int = 50) -> list[dict[str, Any]]:
        result = await self._execute(
            """
            SELECT TOP (:limit) * FROM crm.form_submissions
            WHERE status IN (N'received', N'failed') AND notify_attempts < :max
              AND created_at < DATEADD(second, -:age, SYSUTCDATETIME())
            ORDER BY created_at
            """,
            {"limit": limit, "max": max_attempts, "age": older_than_seconds},
        )
        return [dict(row) for row in result.mappings().all()]

    async def mark_form_submission(self, submission_id: str, **values: Any) -> None:
        sets = ", ".join(f"{key} = :{key}" for key in values)
        await self._execute(
            f"UPDATE crm.form_submissions SET {sets}, updated_at = SYSUTCDATETIME() WHERE submission_id = :id",
            {**values, "id": str(submission_id)},
        )
        await self._session.commit()

    async def form_submissions_to_sync(self, *, form_keys: list[str], max_attempts: int, days: int = 7, limit: int = 50) -> list[dict[str, Any]]:
        """Submissions whose Bitrix lead is still missing (Bitrix down / no endpoint yet)."""
        if not form_keys:
            return []
        names = {f"k{i}": key for i, key in enumerate(form_keys)}
        result = await self._execute(
            f"""
            SELECT TOP (:limit) * FROM crm.form_submissions
            WHERE bitrix_lead_id IS NULL AND bitrix_attempts < :max
              AND form_key IN ({", ".join(":" + k for k in names)})
              AND created_at > DATEADD(day, -:days, SYSUTCDATETIME())
            ORDER BY created_at
            """,
            {"limit": limit, "max": max_attempts, "days": days, **names},
        )
        return [dict(row) for row in result.mappings().all()]

    async def bump_form_bitrix_attempts(self, submission_id: str, error: str | None) -> None:
        await self._execute(
            """
            UPDATE crm.form_submissions SET bitrix_attempts = bitrix_attempts + 1, bitrix_error = :e,
              updated_at = SYSUTCDATETIME() WHERE submission_id = :id
            """,
            {"id": str(submission_id), "e": (error or "")[:500] or None},
        )
        await self._session.commit()

    async def bump_form_attempts(self, submission_id: str) -> None:
        await self._execute(
            "UPDATE crm.form_submissions SET notify_attempts = notify_attempts + 1, updated_at = SYSUTCDATETIME() WHERE submission_id = :id",
            {"id": str(submission_id)},
        )
        await self._session.commit()


    # ------------------------------------------------------------------ company pages (offer / onboarding)

    @staticmethod
    def _page(row: Any) -> dict[str, Any] | None:
        if row is None:
            return None
        page = dict(row)
        try:
            page["config"] = json.loads(page.get("config_json") or "{}")
        except ValueError:
            page["config"] = {}
        return page

    async def get_company_page(self, page_hash: str) -> dict[str, Any] | None:
        result = await self._execute("SELECT * FROM crm.company_pages WHERE page_hash = :h", {"h": page_hash})
        return self._page(result.mappings().first())

    async def company_page_for_deal(self, bitrix_deal_id: int, kind: str) -> dict[str, Any] | None:
        result = await self._execute(
            "SELECT TOP 1 * FROM crm.company_pages WHERE bitrix_deal_id = :d AND kind = :k AND revoked_at IS NULL",
            {"d": int(bitrix_deal_id), "k": kind},
        )
        return self._page(result.mappings().first())

    async def company_page_for_lead(self, lead_id: str, kind: str) -> dict[str, Any] | None:
        result = await self._execute(
            "SELECT TOP 1 * FROM crm.company_pages WHERE lead_id = :l AND kind = :k AND revoked_at IS NULL "
            "ORDER BY created_at DESC",
            {"l": str(lead_id), "k": kind},
        )
        return self._page(result.mappings().first())

    async def insert_company_page(
        self,
        *,
        page_hash: str,
        kind: str,
        bitrix_deal_id: int | None,
        lead_id: str | None,
        company: str,
        slug: str,
        config: dict[str, Any],
        created_by: str | None = None,
    ) -> None:
        await self._execute(
            """
            INSERT INTO crm.company_pages (page_hash, kind, bitrix_deal_id, lead_id, company, slug, config_json, created_by)
            VALUES (:h, :k, :d, :l, :c, :s, :cfg, :by)
            """,
            {
                "h": page_hash,
                "k": kind,
                "d": bitrix_deal_id,
                "l": str(lead_id) if lead_id else None,
                "c": company[:200],
                "s": slug[:60],
                "cfg": json.dumps(config, ensure_ascii=False, default=str),
                "by": (created_by or "")[:100] or None,
            },
        )
        await self._session.commit()

    async def update_company_page(self, page_hash: str, *, company: str, slug: str, config: dict[str, Any]) -> None:
        await self._execute(
            "UPDATE crm.company_pages SET company = :c, slug = :s, config_json = :cfg, updated_at = SYSUTCDATETIME() "
            "WHERE page_hash = :h",
            {"h": page_hash, "c": company[:200], "s": slug[:60], "cfg": json.dumps(config, ensure_ascii=False, default=str)},
        )
        await self._session.commit()

    async def revoke_company_page(self, page_hash: str) -> bool:
        result = await self._execute(
            "UPDATE crm.company_pages SET revoked_at = SYSUTCDATETIME(), updated_at = SYSUTCDATETIME() "
            "WHERE page_hash = :h AND revoked_at IS NULL",
            {"h": page_hash},
        )
        await self._session.commit()
        return bool(result.rowcount)

    async def record_company_page_view(self, page_hash: str) -> bool:
        """Counts a view; True when it was the first one."""
        result = await self._execute(
            """
            UPDATE crm.company_pages
            SET views = views + 1, last_viewed_at = SYSUTCDATETIME(),
                first_viewed_at = COALESCE(first_viewed_at, SYSUTCDATETIME())
            OUTPUT deleted.first_viewed_at AS previous
            WHERE page_hash = :h AND revoked_at IS NULL
            """,
            {"h": page_hash},
        )
        row = result.mappings().first()
        if row is not None:  # the log behind "opens per day" (migrations/20270226)
            await self._execute("INSERT INTO crm.company_page_views (page_hash) VALUES (:h)", {"h": page_hash})
        await self._session.commit()
        return row is not None and row["previous"] is None

    async def company_page_view_times(self, page_hash: str, *, since: Any) -> list[Any]:
        """When the page was opened (UTC), oldest first, from ``since`` on."""
        result = await self._execute(
            "SELECT viewed_at FROM crm.company_page_views WHERE page_hash = :h AND viewed_at >= :s ORDER BY viewed_at",
            {"h": page_hash, "s": since},
        )
        return [row["viewed_at"] for row in result.mappings().all()]

    async def company_page_views_logged_since(self, page_hash: str) -> Any:
        """The first logged open of the page (None: none yet)."""
        result = await self._execute(
            "SELECT MIN(viewed_at) AS first_at FROM crm.company_page_views WHERE page_hash = :h", {"h": page_hash}
        )
        row = result.mappings().first()
        return row["first_at"] if row else None

    async def list_company_pages(self, *, limit: int = 100) -> list[dict[str, Any]]:
        result = await self._execute(
            "SELECT TOP (:n) page_hash, kind, bitrix_deal_id, lead_id, company, slug, views, first_viewed_at, "
            "last_viewed_at, revoked_at, created_at FROM crm.company_pages ORDER BY created_at DESC",
            {"n": max(1, min(limit, 500))},
        )
        return [dict(row) for row in result.mappings().all()]
