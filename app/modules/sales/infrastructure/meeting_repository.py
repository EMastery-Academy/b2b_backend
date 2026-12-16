"""Storage for staff-scheduled meetings and the hosts' Google connections
(migrations/20270221_crm_meetings.sql). Raw SQL, like the rest of the sales module."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlmodel.ext.asyncio.session import AsyncSession

COLUMNS = (
    "meeting_id, entity, bitrix_id, lead_id, customer_name, company, host_user_id, start_at, duration_minutes, "
    "title, agenda, guests_json, google_event_id, event_url, meet_link, status, source, crm_synced, last_error, "
    "revision, created_by, created_at, updated_at"
)
WRITABLE = frozenset({
    "host_user_id", "start_at", "duration_minutes", "title", "agenda", "guests", "google_event_id", "event_url",
    "meet_link", "status", "crm_synced", "last_error",
})


def naive_utc(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value


def _meeting(row: Any) -> dict[str, Any]:
    out = dict(row)
    out["start_at"] = out["start_at"].replace(tzinfo=UTC)
    out["guests"] = json.loads(out.pop("guests_json") or "[]")
    out["crm_synced"] = bool(out["crm_synced"])
    out["lead_id"] = str(out["lead_id"]) if out["lead_id"] else None
    return out


class ActiveMeetingExists(Exception):
    """The record already has a scheduled meeting."""


class MeetingRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _execute(self, sql: str, params: dict[str, Any] | None = None):
        return await self._session.execute(text(sql), params or {})

    async def _one(self, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
        row = (await self._execute(sql, params)).mappings().first()
        return _meeting(row) if row else None

    # ------------------------------------------------------------------ meetings

    async def insert(self, values: dict[str, Any]) -> None:
        """Closes the record's past meeting first, so one row per record is ``scheduled``."""
        key = {"entity": values["entity"], "bitrix_id": int(values["bitrix_id"])}
        try:
            await self._execute(
                "UPDATE crm.meetings SET status = N'done', updated_at = SYSUTCDATETIME() WHERE entity = :entity "
                "AND bitrix_id = :bitrix_id AND status = N'scheduled' "
                "AND DATEADD(minute, duration_minutes, start_at) < SYSUTCDATETIME()", key)
            await self._execute(
                "INSERT INTO crm.meetings (meeting_id, entity, bitrix_id, lead_id, customer_name, company, host_user_id, "
                "start_at, duration_minutes, title, agenda, guests_json, source, created_by) VALUES (:meeting_id, :entity, "
                ":bitrix_id, :lead_id, :customer_name, :company, :host_user_id, :start_at, :duration_minutes, :title, "
                ":agenda, :guests_json, :source, :created_by)",
                {**{name: values.get(name) for name in ("meeting_id", "lead_id", "customer_name", "company", "host_user_id",
                                                        "duration_minutes", "title", "agenda", "source", "created_by")},
                 **key, "start_at": naive_utc(values["start_at"]),
                 "guests_json": json.dumps(values.get("guests") or [], ensure_ascii=False)})
            await self._session.commit()
        except IntegrityError:
            await self._session.rollback()
            raise ActiveMeetingExists from None

    async def get(self, meeting_id: str) -> dict[str, Any] | None:
        return await self._one(f"SELECT {COLUMNS} FROM crm.meetings WHERE meeting_id = :id", {"id": meeting_id})

    async def active(self, entity: str, bitrix_id: int) -> dict[str, Any] | None:
        """The record's scheduled meeting that has not ended."""
        return await self._one(
            f"SELECT TOP 1 {COLUMNS} FROM crm.meetings WHERE entity = :e AND bitrix_id = :id AND status = N'scheduled' "
            "AND DATEADD(minute, duration_minutes, start_at) >= SYSUTCDATETIME()", {"e": entity, "id": int(bitrix_id)})

    async def made_link(self, link: str) -> bool:
        """True when one of our meetings created this Meet link (not one a rep typed)."""
        row = (await self._execute("SELECT TOP 1 1 AS x FROM crm.meetings WHERE meet_link = :link", {"link": link})).first()
        return row is not None

    async def update(self, meeting_id: str, *, revision: int | None = None, **values: Any) -> bool:
        """False when ``revision`` (the one the caller loaded) is no longer current."""
        unknown = set(values) - WRITABLE
        if unknown:
            raise ValueError(f"not writable: {sorted(unknown)}")
        params: dict[str, Any] = {"id": meeting_id}
        sets = []
        for name, value in values.items():
            if name == "guests":
                name, value = "guests_json", json.dumps(value or [], ensure_ascii=False)
            elif name == "start_at":
                value = naive_utc(value)
            elif name == "last_error" and value:
                value = str(value)[:400]
            sets.append(f"{name} = :{name}")
            params[name] = value
        where = "meeting_id = :id"
        if revision is not None:
            sets.append("revision = revision + 1")
            where += " AND revision = :revision"
            params["revision"] = revision
        result = await self._execute(
            f"UPDATE crm.meetings SET {', '.join(sets)}, updated_at = SYSUTCDATETIME() WHERE {where}", params)
        await self._session.commit()
        return bool(result.rowcount)

    async def list(
        self, *, start: datetime | None = None, end: datetime | None = None, host_user_id: int | None = None,
        lead_id: str | None = None, entity: str | None = None, bitrix_id: int | None = None,
        status: str | None = None, limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Soonest first from ``start``; without one, newest first (history)."""
        where, params = ["1 = 1"], {"n": max(1, min(limit, 500))}
        for clause, name, value in (
            ("start_at >= :start", "start", naive_utc(start) if start else None),
            ("start_at < :end", "end", naive_utc(end) if end else None),
            ("host_user_id = :host", "host", host_user_id),
            ("lead_id = :lead", "lead", lead_id),
            ("entity = :entity", "entity", entity),
            ("bitrix_id = :bitrix", "bitrix", bitrix_id),
            ("status = :status", "status", status),
        ):
            if value is not None:
                where.append(clause)
                params[name] = value
        rows = await self._execute(
            f"SELECT TOP (:n) {COLUMNS} FROM crm.meetings WHERE {' AND '.join(where)} "
            f"ORDER BY start_at {'ASC' if start else 'DESC'}", params)
        return [_meeting(row) for row in rows.mappings().all()]

    async def reassign(self, meeting_id: str, *, entity: str, bitrix_id: int) -> None:
        await self._execute(
            "UPDATE crm.meetings SET entity = :e, bitrix_id = :b, crm_synced = 0, updated_at = SYSUTCDATETIME() "
            "WHERE meeting_id = :id", {"id": meeting_id, "e": entity, "b": int(bitrix_id)})
        await self._session.commit()

    async def cancelled_unsynced(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """Cancelled here, but the CRM could not be reached to clear its date."""
        rows = await self._execute(
            f"SELECT TOP (:n) {COLUMNS} FROM crm.meetings WHERE status = N'cancelled' AND crm_synced = 0 "
            "AND start_at > SYSUTCDATETIME()", {"n": limit})
        return [_meeting(row) for row in rows.mappings().all()]

    async def upcoming(self, *, days: int = 30, limit: int = 100) -> list[dict[str, Any]]:
        now = datetime.now(UTC)
        return await self.list(start=now, end=now + timedelta(days=days), status="scheduled", limit=limit)

    # ------------------------------------------------------------------ hosts

    async def accounts(self) -> list[dict[str, Any]]:
        """Connected hosts, without their tokens."""
        rows = await self._execute(
            "SELECT crm_user_id, google_email, status, last_error, connected_by, connected_at FROM crm.google_accounts "
            "ORDER BY crm_user_id")
        return [dict(row) for row in rows.mappings().all()]

    async def recent_assignees(self) -> list[int]:
        """Reps who own a lead touched in the last 90 days: each of them may host a meeting."""
        rows = await self._execute(
            "SELECT TOP 30 assigned_user_id FROM crm.leads WHERE assigned_user_id IS NOT NULL "
            "AND updated_at > DATEADD(day, -90, SYSUTCDATETIME()) GROUP BY assigned_user_id ORDER BY COUNT(*) DESC")
        return [int(row["assigned_user_id"]) for row in rows.mappings().all()]

    async def account(self, crm_user_id: int) -> dict[str, Any] | None:
        row = (await self._execute(
            "SELECT crm_user_id, google_email, refresh_token_enc, status FROM crm.google_accounts WHERE crm_user_id = :u",
            {"u": int(crm_user_id)})).mappings().first()
        return dict(row) if row else None

    async def save_account(self, crm_user_id: int, *, email: str, token_enc: str, connected_by: str | None) -> None:
        await self._execute(
            "MERGE crm.google_accounts WITH (HOLDLOCK) AS t USING (SELECT :u AS u) AS s ON t.crm_user_id = s.u "
            "WHEN MATCHED THEN UPDATE SET google_email = :email, refresh_token_enc = :token, status = N'connected', "
            "last_error = NULL, connected_by = :who, connected_at = SYSUTCDATETIME(), updated_at = SYSUTCDATETIME() "
            "WHEN NOT MATCHED THEN INSERT (crm_user_id, google_email, refresh_token_enc, connected_by) "
            "VALUES (:u, :email, :token, :who);",
            {"u": int(crm_user_id), "email": email, "token": token_enc, "who": connected_by})
        await self._session.commit()

    async def mark_reconnect(self, crm_user_id: int, error: str) -> bool:
        """True the first time (so the host is told once)."""
        result = await self._execute(
            "UPDATE crm.google_accounts SET status = N'reconnect_needed', last_error = :e, updated_at = SYSUTCDATETIME() "
            "WHERE crm_user_id = :u AND status <> N'reconnect_needed'", {"u": int(crm_user_id), "e": error[:400]})
        await self._session.commit()
        return bool(result.rowcount)

    async def delete_account(self, crm_user_id: int) -> None:
        await self._execute("DELETE FROM crm.google_accounts WHERE crm_user_id = :u", {"u": int(crm_user_id)})
        await self._session.commit()

    # ------------------------------------------------------------------ one-time OAuth states

    async def save_state(self, state_hash: str, *, crm_user_id: int, verifier: str, created_by: str | None,
                         expires_at: datetime) -> None:
        await self._execute("DELETE FROM crm.google_oauth_states WHERE expires_at < SYSUTCDATETIME()")
        await self._execute(
            "INSERT INTO crm.google_oauth_states (state_hash, crm_user_id, code_verifier, created_by, expires_at) "
            "VALUES (:h, :u, :v, :who, :exp)",
            {"h": state_hash, "u": int(crm_user_id), "v": verifier, "who": created_by, "exp": naive_utc(expires_at)})
        await self._session.commit()

    async def take_state(self, state_hash: str) -> dict[str, Any] | None:
        """Single use: the row is deleted as it is read."""
        row = (await self._execute(
            "DELETE FROM crm.google_oauth_states OUTPUT deleted.crm_user_id, deleted.code_verifier, deleted.created_by, "
            "CASE WHEN deleted.expires_at > SYSUTCDATETIME() THEN 1 ELSE 0 END AS valid WHERE state_hash = :h",
            {"h": state_hash})).mappings().first()
        await self._session.commit()
        return dict(row) if row and row["valid"] else None
