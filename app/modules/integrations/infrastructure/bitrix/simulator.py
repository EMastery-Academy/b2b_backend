"""A stand-in for the Bitrix24 portal while its REST API is unavailable (``CRM_BITRIX_MODE=simulate``).

It implements the same methods as ``BitrixCrmAdapter`` and returns records in the exact
shape the REST API does (string ids, ``STATUS_ID``/``STATUS_SEMANTIC_ID``, ``EMAIL``/``PHONE``
as ``[{VALUE, VALUE_TYPE}]``, ``UF_*`` fields, ``DATE_MODIFY`` in portal time), so the journeys,
the router and the reconciler run unchanged. Records live in ``crm.sim_records`` (shared by the
API and the worker) with ids from 9 000 000, so they can never collide with real Bitrix ids;
every call is logged in ``crm.sim_calls``.

The admin simulator endpoints (``/admin/crm/sim``) play the sales rep: change a status, book a
meeting, mark attendance, convert, move a deal. Nothing here talks to the network.
"""

from __future__ import annotations

import copy
import json
import logging
from datetime import UTC, datetime, timedelta, timezone
from typing import Any, Protocol

from app.modules.integrations.domain.conventions import BACKEND_TAG, ORIGINATOR_ID, same_phone

logger = logging.getLogger("app.crm.bitrix_sim")

SIM_ID_START = 9_000_000
DELETED_MARK = "__deleted__"  # tombstone of a deleted record (reads answer "Not found")
PORTAL_TZ = timezone(timedelta(hours=3))

# Lead statuses and Closing-pipeline stages of crm.emasteryacademy.com (README §6), plus
# "Meeting Done" (attended) which the portal still needs to create.
LEAD_STATUSES: tuple[tuple[str, str, int, str | None], ...] = (
    ("NEW", "New Lead", 10, None),
    ("UC_4Z3HL4", "Call attempts / محاولات الاتصال", 20, None),
    ("UC_NOANS1", "No Answer 1 / لم يرد 1", 21, None),
    ("UC_NOANS2", "No Answer 2 / لم يرد 2", 22, None),
    ("UC_NOANS3", "No Answer 3 / لم يرد 3", 23, None),
    ("IN_PROCESS", "Send a Welcome Message ✉️", 25, None),
    ("PROCESSED", "Call me Again", 30, None),
    ("UC_OBU0PZ", "Meeting Scheduling", 40, None),
    ("UC_GXBGJR", "Meeting Scheduled", 50, None),
    ("UC_5F367I", "Meeting Postponed", 55, None),
    ("UC_JJYS0W", "Meeting Missed", 56, None),
    ("UC_MEETDONE", "Meeting Done", 60, None),
    ("CONVERTED", "Good Lead", 100, "S"),
    ("UC_NURTURE", "متردد / Nurturing", 108, "F"),
    ("UC_B9S95W", "Retarget", 110, "F"),
    ("2", "Not a Lead", 115, "F"),
    ("JUNK", "Junk Lead", 120, "F"),
    ("1", "Wrong Number", 125, "F"),
    ("UC_GFO8MP", "B2C", 130, "F"),
    ("3", "Archive", 135, "F"),
)
DEAL_STAGES: tuple[tuple[str, str, int, str | None], ...] = (
    ("NEW", "New Deal", 30, None),
    ("UC_MTGHELD", "تم الاجتماع", 35, None),
    ("PREPAYMENT_INVOICE", "Draft Technical & Financial Proposal", 40, None),
    ("UC_1S3V5Q", "Sent/Follow up", 50, None),
    ("UC_HESITANT", "متردد / نيرتشر", 55, None),
    ("UC_TZHO3T", "Check payment / send invoice", 60, None),
    ("EXECUTING", "In progress", 70, None),
    ("FINAL_INVOICE", "Final invoice", 80, None),
    ("WON", "Deal won", 90, "S"),
    ("LOSE", "Deal lost", 100, "F"),
    ("UC_QJWJZU", "B2C", 110, "F"),
)
USERS: dict[int, dict[str, Any]] = {
    14: {"ID": "14", "ACTIVE": True, "NAME": "Ebrahim", "LAST_NAME": "", "EMAIL": "ebrahim@emasteryacademy.com",
         "WORK_PHONE": "", "PERSONAL_MOBILE": ""},
    216: {"ID": "216", "ACTIVE": True, "NAME": "Integration", "LAST_NAME": "User", "EMAIL": "",
          "WORK_PHONE": "", "PERSONAL_MOBILE": ""},
}

_LEAD_SEMANTICS = {sid: sem for sid, _, _, sem in LEAD_STATUSES}
_DEAL_SEMANTICS = {sid: sem for sid, _, _, sem in DEAL_STAGES}


def portal_time(value: datetime | None = None) -> str:
    """Bitrix REST datetime format: ``2026-12-01T14:05:12+03:00``."""
    return (value or datetime.now(UTC)).astimezone(PORTAL_TZ).replace(microsecond=0).isoformat()


def _multi(values: Any, kind: str) -> list[dict[str, Any]]:
    """Normalise EMAIL/PHONE to the REST shape (adds ID and TYPE_ID like Bitrix does)."""
    out: list[dict[str, Any]] = []
    for index, item in enumerate(values or [], start=1):
        if isinstance(item, dict) and item.get("VALUE"):
            out.append({"ID": str(index), "VALUE_TYPE": item.get("VALUE_TYPE") or "WORK",
                        "VALUE": str(item["VALUE"]), "TYPE_ID": kind})
    return out


# =========================================================================== storage


class SimStore(Protocol):
    async def get(self, entity: str, record_id: int) -> dict[str, Any] | None: ...
    async def put(self, entity: str, record_id: int, fields: dict[str, Any]) -> None: ...
    async def delete(self, entity: str, record_id: int) -> bool: ...
    async def insert(self, entity: str, fields: dict[str, Any]) -> int: ...
    async def all(self, entity: str) -> list[dict[str, Any]]: ...
    async def log(self, method: str, params: Any, result: Any) -> None: ...
    async def calls(self, limit: int) -> list[dict[str, Any]]: ...
    async def reset(self) -> None: ...


class MemorySimStore:
    """In-process store (unit tests, scripts)."""

    def __init__(self) -> None:
        self.records: dict[tuple[str, int], dict[str, Any]] = {}
        self.call_log: list[dict[str, Any]] = []

    async def get(self, entity: str, record_id: int) -> dict[str, Any] | None:
        found = self.records.get((entity, int(record_id)))
        return copy.deepcopy(found) if found is not None and not found.get(DELETED_MARK) else None

    async def put(self, entity: str, record_id: int, fields: dict[str, Any]) -> None:
        self.records[(entity, int(record_id))] = copy.deepcopy(fields)

    async def delete(self, entity: str, record_id: int) -> bool:
        if await self.get(entity, record_id) is None:
            return False
        self.records[(entity, int(record_id))] = {DELETED_MARK: True}  # ids are never reused
        return True

    async def insert(self, entity: str, fields: dict[str, Any]) -> int:
        ids = [rid for (ent, rid) in self.records if ent == entity]
        new_id = max(ids, default=SIM_ID_START - 1) + 1
        await self.put(entity, new_id, {**fields, "ID": str(new_id)})
        return new_id

    async def all(self, entity: str) -> list[dict[str, Any]]:
        return [copy.deepcopy(v) for (ent, _), v in sorted(self.records.items()) if ent == entity and not v.get(DELETED_MARK)]

    async def log(self, method: str, params: Any, result: Any) -> None:
        self.call_log.append({"method": method, "params": params, "result": result})

    async def calls(self, limit: int) -> list[dict[str, Any]]:
        return list(reversed(self.call_log))[:limit]

    async def reset(self) -> None:
        self.records.clear()
        self.call_log.clear()


class SqlSimStore:
    """``crm.sim_records`` / ``crm.sim_calls`` (migration 20270108), one short session per call."""

    async def _run(self, sql: str, params: dict[str, Any] | None = None, *, commit: bool = False):
        from sqlalchemy import text

        from app.modules.integrations.infrastructure.database import integrations_session as crm_session

        async with crm_session() as session:
            result = await session.execute(text(sql), params or {})
            rows = [dict(row) for row in result.mappings().all()] if result.returns_rows else []
            if commit:
                await session.commit()
            return rows

    async def get(self, entity: str, record_id: int) -> dict[str, Any] | None:
        rows = await self._run(
            "SELECT fields_json FROM crm.sim_records WHERE entity = :e AND id = :id", {"e": entity, "id": int(record_id)}
        )
        found = json.loads(rows[0]["fields_json"]) if rows else None
        return None if found is None or found.get(DELETED_MARK) else found

    async def put(self, entity: str, record_id: int, fields: dict[str, Any]) -> None:
        await self._run(
            """
            MERGE crm.sim_records WITH (HOLDLOCK) AS target
            USING (SELECT :e AS entity, :id AS id) AS source ON target.entity = source.entity AND target.id = source.id
            WHEN MATCHED THEN UPDATE SET fields_json = :f, updated_at = SYSUTCDATETIME()
            WHEN NOT MATCHED THEN INSERT (entity, id, fields_json) VALUES (:e, :id, :f);
            """,
            {"e": entity, "id": int(record_id), "f": json.dumps(fields, ensure_ascii=False)},
            commit=True,
        )

    async def delete(self, entity: str, record_id: int) -> bool:
        """Bitrix never reuses an id: keep a tombstone row (``insert`` numbers from MAX(id))."""
        if await self.get(entity, record_id) is None:
            return False
        await self.put(entity, record_id, {DELETED_MARK: True})
        return True

    async def insert(self, entity: str, fields: dict[str, Any]) -> int:
        rows = await self._run(
            """
            SET NOCOUNT ON;
            DECLARE @id BIGINT;
            SELECT @id = ISNULL(MAX(id), :start - 1) + 1 FROM crm.sim_records WITH (UPDLOCK, HOLDLOCK) WHERE entity = :e;
            INSERT INTO crm.sim_records (entity, id, fields_json)
            VALUES (:e, @id, JSON_MODIFY(CAST(:f AS NVARCHAR(MAX)), '$.ID', CAST(@id AS NVARCHAR(20))));
            SELECT @id AS id;
            """,
            {"e": entity, "start": SIM_ID_START, "f": json.dumps(fields, ensure_ascii=False)},
            commit=True,
        )
        return int(rows[0]["id"])

    async def all(self, entity: str) -> list[dict[str, Any]]:
        rows = await self._run("SELECT fields_json FROM crm.sim_records WHERE entity = :e ORDER BY id", {"e": entity})
        records = [json.loads(row["fields_json"]) for row in rows]
        return [record for record in records if not record.get(DELETED_MARK)]

    async def log(self, method: str, params: Any, result: Any) -> None:
        try:
            await self._run(
                "INSERT INTO crm.sim_calls (method, params_json, result_json) VALUES (:m, :p, :r)",
                {
                    "m": method,
                    "p": json.dumps(params, ensure_ascii=False, default=str)[:20000],
                    "r": json.dumps(result, ensure_ascii=False, default=str)[:20000],
                },
                commit=True,
            )
        except Exception:  # noqa: BLE001 - the call log is diagnostics only
            logger.warning("crm_sim_call_log_failed", extra={"method": method})

    async def calls(self, limit: int) -> list[dict[str, Any]]:
        rows = await self._run(
            "SELECT TOP (:n) call_id, method, params_json, result_json, created_at FROM crm.sim_calls ORDER BY call_id DESC",
            {"n": int(limit)},
        )
        return [
            {
                "call_id": row["call_id"],
                "method": row["method"],
                "params": json.loads(row["params_json"] or "null"),
                "result": json.loads(row["result_json"] or "null"),
                "at": row["created_at"].isoformat() if row["created_at"] else None,
            }
            for row in rows
        ]

    async def reset(self) -> None:
        await self._run("DELETE FROM crm.sim_records; DELETE FROM crm.sim_calls;", commit=True)


# =========================================================================== adapter


class SimulatedBitrixAdapter:
    """Same surface as ``BitrixCrmAdapter``; every call is logged with its REST method name."""

    simulated = True

    def __init__(self, store: SimStore | None = None) -> None:
        self.store: SimStore = store or SqlSimStore()

    async def _logged(self, method: str, params: Any, result: Any) -> Any:
        await self.store.log(method, params, result)
        return result

    # ------------------------------------------------------------------ leads

    async def find_lead_by_origin(self, origin_id: str, originator: str = ORIGINATOR_ID) -> int | None:
        found = next(
            (int(r["ID"]) for r in await self.store.all("lead")
             if r.get("ORIGINATOR_ID") == originator and r.get("ORIGIN_ID") == origin_id),
            None,
        )
        return await self._logged("crm.lead.list", {"filter": {"ORIGIN_ID": origin_id}}, found)

    async def add_lead(self, fields: dict[str, Any]) -> int:
        now = portal_time()
        record = {
            "TITLE": "", "NAME": "", "LAST_NAME": "", "STATUS_ID": "NEW", "STATUS_SEMANTIC_ID": "P",
            "SOURCE_ID": "WEB", "OPPORTUNITY": "0.00", "CURRENCY_ID": "USD", "ASSIGNED_BY_ID": "1",
            "CREATED_BY_ID": "216", "MODIFY_BY_ID": "216", "OPENED": "Y", "DATE_CREATE": now, "DATE_MODIFY": now,
            **copy.deepcopy(fields),
        }
        record["EMAIL"] = _multi(fields.get("EMAIL"), "EMAIL")
        record["PHONE"] = _multi(fields.get("PHONE"), "PHONE")
        record["HAS_EMAIL"] = "Y" if record["EMAIL"] else "N"
        record["HAS_PHONE"] = "Y" if record["PHONE"] else "N"
        record["ASSIGNED_BY_ID"] = str(record.get("ASSIGNED_BY_ID") or "1")
        record["STATUS_SEMANTIC_ID"] = _LEAD_SEMANTICS.get(record["STATUS_ID"]) or "P"
        new_id = await self.store.insert("lead", record)
        return await self._logged("crm.lead.add", {"fields": fields}, new_id)

    async def get_lead(self, lead_id: int) -> dict[str, Any] | None:
        return await self._logged("crm.lead.get", {"id": lead_id}, await self.store.get("lead", lead_id))

    async def update_lead(self, lead_id: int, fields: dict[str, Any]) -> None:
        record = await self.store.get("lead", lead_id)
        if record is None:
            await self._logged("crm.lead.update", {"id": lead_id, "fields": fields}, "ERROR_NOT_FOUND")
            from app.modules.integrations.infrastructure.bitrix.client import BitrixError

            raise BitrixError("crm.lead.update", "NOT_FOUND", "Not found")
        self._merge_multi(record, fields)
        if "STATUS_ID" in fields:
            record["STATUS_SEMANTIC_ID"] = _LEAD_SEMANTICS.get(str(fields["STATUS_ID"])) or "P"
        record["DATE_MODIFY"] = portal_time()
        await self.store.put("lead", lead_id, record)
        await self._logged("crm.lead.update", {"id": lead_id, "fields": fields}, True)

    # ------------------------------------------------------------------ deals / contacts / users

    async def get_deal(self, deal_id: int) -> dict[str, Any] | None:
        return await self._logged("crm.deal.get", {"id": deal_id}, await self.store.get("deal", deal_id))

    async def update_deal(self, deal_id: int, fields: dict[str, Any]) -> None:
        record = await self.store.get("deal", deal_id)
        if record is None:
            from app.modules.integrations.infrastructure.bitrix.client import BitrixError

            raise BitrixError("crm.deal.update", "NOT_FOUND", "Not found")
        self._merge_multi(record, fields)
        if "STAGE_ID" in fields:
            record["MOVED_TIME"] = portal_time()
            record["STAGE_SEMANTIC_ID"] = _DEAL_SEMANTICS.get(str(fields["STAGE_ID"]).split(":")[-1]) or "P"
            record["CLOSED"] = "Y" if record["STAGE_SEMANTIC_ID"] in ("S", "F") else "N"
        record["DATE_MODIFY"] = portal_time()
        await self.store.put("deal", deal_id, record)
        await self._logged("crm.deal.update", {"id": deal_id, "fields": fields}, True)

    async def deals_for_lead(self, lead_id: int) -> list[dict[str, Any]]:
        rows = [
            {"ID": r["ID"], "STAGE_ID": r.get("STAGE_ID"), "CATEGORY_ID": r.get("CATEGORY_ID")}
            for r in reversed(await self.store.all("deal"))
            if str(r.get("LEAD_ID") or "") == str(lead_id)
        ]
        return await self._logged("crm.deal.list", {"filter": {"LEAD_ID": lead_id}}, rows)

    async def list_deals(self, *, category_id: int | None, stages: list[str], limit: int = 50) -> list[dict[str, Any]]:
        wanted = {str(stage) for stage in stages}
        rows = [
            dict(r) for r in reversed(await self.store.all("deal"))
            if str(r.get("STAGE_ID") or "") in wanted
            and (category_id is None or str(r.get("CATEGORY_ID") or "0") == str(category_id))
        ][: max(1, min(limit, 50))]
        for row in rows:
            contact = await self.store.get("contact", int(row["CONTACT_ID"])) if str(row.get("CONTACT_ID") or "").isdigit() else None
            if contact:
                row.update({k: contact.get(k) for k in ("NAME", "LAST_NAME", "EMAIL", "PHONE")})
        return await self._logged("crm.deal.list", {"filter": {"STAGE_ID": sorted(wanted), "CATEGORY_ID": category_id}}, rows)

    async def get_contact(self, contact_id: int) -> dict[str, Any] | None:
        return await self._logged("crm.contact.get", {"id": contact_id}, await self.store.get("contact", contact_id))

    async def get_user(self, user_id: int) -> dict[str, Any] | None:
        return await self._logged("user.get", {"ID": user_id}, copy.deepcopy(USERS.get(int(user_id))))

    async def find_duplicates(self, *, emails: list[str], phones: list[str]) -> dict[str, list[int]]:
        found: dict[str, list[int]] = {}
        for entity in ("lead", "contact"):
            for record in await self.store.all(entity):
                record_emails = [item.get("VALUE", "").lower() for item in record.get("EMAIL") or []]
                record_phones = [item.get("VALUE", "") for item in record.get("PHONE") or []]
                hit = any(e and e.lower() in record_emails for e in emails) or any(
                    p and any(same_phone(p, rp) for rp in record_phones) for p in phones
                )
                if hit:
                    found.setdefault(entity.upper(), []).append(int(record["ID"]))
        return await self._logged("crm.duplicate.findbycomm", {"emails": emails, "phones": phones}, found)

    # ------------------------------------------------------------------ timeline, tasks, email

    async def add_task(
        self, *, title: str, description: str, responsible_id: int, deadline_iso: str, bindings: list[str]
    ) -> int:
        fields = {"TITLE": title, "DESCRIPTION": description, "RESPONSIBLE_ID": str(responsible_id),
                  "DEADLINE": deadline_iso, "UF_CRM_TASK": bindings, "TAGS": [BACKEND_TAG], "STATUS": "2",
                  "CREATED_DATE": portal_time()}
        task_id = await self.store.insert("task", fields)
        return await self._logged("tasks.task.add", {"fields": fields}, task_id)

    async def add_comment(self, *, entity_type: str, entity_id: int, text: str) -> int:
        fields = {"ENTITY_TYPE": entity_type, "ENTITY_ID": str(entity_id), "COMMENT": f"{text}\n\n— {BACKEND_TAG}",
                  "CREATED": portal_time()}
        comment_id = await self.store.insert("comment", fields)
        return await self._logged("crm.timeline.comment.add", {"fields": fields}, comment_id)

    async def find_activity_by_origin(self, origin_id: str) -> int | None:
        found = next(
            (int(r["ID"]) for r in await self.store.all("activity") if r.get("ORIGIN_ID") == origin_id), None
        )
        return await self._logged("crm.activity.list", {"filter": {"ORIGIN_ID": origin_id}}, found)

    async def send_email_activity(
        self,
        *,
        owner_type_id: int,
        owner_id: int,
        communication: dict[str, Any],
        responsible_id: int,
        message_from: str,
        subject: str,
        html: str,
        origin_id: str,
    ) -> int:
        """Recorded only: a simulated portal has no mailbox, so nothing is delivered."""
        fields = {"OWNER_TYPE_ID": str(owner_type_id), "OWNER_ID": str(owner_id), "TYPE_ID": "4", "DIRECTION": "2",
                  "SUBJECT": subject, "RESPONSIBLE_ID": str(responsible_id), "COMMUNICATIONS": [communication],
                  "SETTINGS": {"MESSAGE_FROM": message_from}, "ORIGINATOR_ID": ORIGINATOR_ID, "ORIGIN_ID": origin_id,
                  "COMPLETED": "Y", "CREATED": portal_time()}
        activity_id = await self.store.insert("activity", fields)
        return await self._logged("crm.activity.add", {"fields": {**fields, "DESCRIPTION": f"<{len(html)} chars>"}}, activity_id)

    async def start_process(self, *, template_id: int, document_id: list[str]) -> str:
        return await self._logged("bizproc.workflow.start", {"TEMPLATE_ID": template_id, "DOCUMENT_ID": document_id}, "sim")

    async def list_process_templates(self) -> list[dict[str, Any]]:
        return await self._logged("bizproc.workflow.template.list", {}, [])

    async def profile(self) -> dict[str, Any]:
        return {"ID": "216", "ADMIN": True}

    async def is_admin(self) -> bool:
        return True

    # ------------------------------------------------------------------ configuration

    async def _statuses(self, entity_id: str) -> list[dict[str, Any]]:
        """Built-in rows (with edits from ``status_override``) plus added rows; deleted ones dropped."""
        base = {"STATUS": LEAD_STATUSES, "DEAL_STAGE": DEAL_STAGES}.get(entity_id, ())
        system = {"NEW", "CONVERTED", "JUNK", "WON", "LOSE"}
        overrides = await self._status_overrides(entity_id)
        rows = []
        for sid, name, sort, sem in base:
            row = {"ENTITY_ID": entity_id, "STATUS_ID": sid, "NAME": name, "SORT": str(sort),
                   "SEMANTICS": sem, "SYSTEM": "Y" if sid in system else "N"}
            edit = overrides.get(sid) or {}
            row.update({k: v for k, v in edit.items() if k in ("NAME", "SORT", "COLOR", "DELETED")})
            rows.append(row)
        rows += [dict(r) for r in await self.store.all("status") if r.get("ENTITY_ID") == entity_id]
        live = [r for r in rows if r.get("DELETED") != "Y"]
        return sorted(live, key=lambda r: int(r.get("SORT") or 0))

    async def list_statuses(self, entity_id: str) -> list[dict[str, Any]]:
        rows = await self._statuses(entity_id)
        return await self._logged("crm.status.list", {"filter": {"ENTITY_ID": entity_id}}, rows)

    async def add_status(self, fields: dict[str, Any]) -> int:
        status_id = await self.store.insert("status", {k: str(v) for k, v in fields.items()})
        return await self._logged("crm.status.add", {"fields": fields}, status_id)

    async def list_userfields(self, entity: str) -> list[dict[str, Any]]:
        rows = [{"FIELD_NAME": "UF_CRM_SA_TAGS", "USER_TYPE_ID": "string", "MULTIPLE": "Y"}]
        rows += [r for r in await self.store.all("userfield") if r.get("ENTITY") == entity]
        return await self._logged(f"crm.{entity}.userfield.list", {}, rows)

    async def add_userfield(self, entity: str, fields: dict[str, Any]) -> int:
        name = str(fields.get("FIELD_NAME") or "")
        stored = {**fields, "FIELD_NAME": name if name.startswith("UF_CRM_") else f"UF_CRM_{name}", "ENTITY": entity}
        field_id = await self.store.insert("userfield", stored)
        return await self._logged(f"crm.{entity}.userfield.add", {"fields": fields}, field_id)

    async def list_deal_categories(self) -> list[dict[str, Any]]:
        rows = [{"id": 0, "name": "Closing pipeline", "sort": 100}]
        rows += [{"id": int(r["CATEGORY"]), "name": r.get("name"), "sort": int(r.get("sort") or 0)}
                 for r in await self.store.all("category")]
        return await self._logged("crm.category.list", {"entityTypeId": 2}, rows)

    # ------------------------------------------------------------------ admin (CrmAdmin)

    async def _status_overrides(self, entity_id: str) -> dict[str, dict[str, Any]]:
        return {str(r.get("STATUS_ID")): r for r in await self.store.all("status_override")
                if r.get("ENTITY_ID") == entity_id}

    async def update_status(self, entity_id: str, status_id: str, fields: dict[str, Any]) -> None:
        from app.modules.integrations.infrastructure.bitrix.client import BitrixError

        rows = await self._statuses(entity_id)
        if not any(str(r.get("STATUS_ID")) == status_id for r in rows):
            raise BitrixError("crm.status.list", "NOT_FOUND", f"{status_id} is not in {entity_id}")
        added = next((r for r in await self.store.all("status")
                      if r.get("ENTITY_ID") == entity_id and r.get("STATUS_ID") == status_id), None)
        clean = {k: str(v) for k, v in fields.items()}
        if added is not None:
            await self.store.put("status", int(added["ID"]), {**added, **clean})
        else:
            current = (await self._status_overrides(entity_id)).get(status_id)
            if current is not None:
                await self.store.put("status_override", int(current["ID"]), {**current, **clean})
            else:
                await self.store.insert("status_override", {"ENTITY_ID": entity_id, "STATUS_ID": status_id, **clean})
        await self._logged("crm.status.update", {"entity": entity_id, "status": status_id, "fields": fields}, True)

    async def delete_status(self, entity_id: str, status_id: str) -> None:
        await self.update_status(entity_id, status_id, {"DELETED": "Y"})
        await self._logged("crm.status.delete", {"entity": entity_id, "status": status_id}, True)

    async def any_in_status(self, entity: str, status_id: str, category_id: int | None = None) -> bool:
        key = "STATUS_ID" if entity == "lead" else "STAGE_ID"
        hit = any(
            str(r.get(key) or "") == status_id
            and (entity == "lead" or category_id is None or str(r.get("CATEGORY_ID") or "0") == str(category_id))
            for r in await self.store.all(entity)
        )
        return await self._logged(f"crm.{entity}.list", {"filter": {key: status_id}}, hit)

    async def entity_fields(self, entity: str) -> dict[str, Any]:
        def f(title: str, kind: str = "string", *, read_only: bool = False, multiple: bool = False) -> dict[str, Any]:
            return {"type": kind, "title": title, "isReadOnly": read_only, "isMultiple": multiple, "isRequired": False}

        common = {"ID": f("ID", "integer", read_only=True), "COMMENTS": f("Comment"),
                  "ASSIGNED_BY_ID": f("Responsible", "user"), "DATE_CREATE": f("Created", "datetime", read_only=True)}
        by_entity = {
            "lead": {"TITLE": f("Lead name"), "NAME": f("First name"), "LAST_NAME": f("Last name"),
                     "COMPANY_TITLE": f("Company name"), "POST": f("Position"), "STATUS_ID": f("Status", "crm_status"),
                     "SOURCE_ID": f("Source", "crm_status"), "SOURCE_DESCRIPTION": f("Source information"),
                     "OPPORTUNITY": f("Total", "double"), "CURRENCY_ID": f("Currency", "crm_currency"),
                     "EMAIL": f("E-mail", "crm_multifield", multiple=True),
                     "PHONE": f("Phone", "crm_multifield", multiple=True),
                     "WEB": f("Website", "crm_multifield", multiple=True),
                     "ADDRESS_COUNTRY_CODE": f("Country code"), "UF_CRM_SA_TAGS": f("SA tags", multiple=True)},
            "deal": {"TITLE": f("Name"), "STAGE_ID": f("Stage", "crm_status"), "CATEGORY_ID": f("Pipeline", "crm_category"),
                     "OPPORTUNITY": f("Total", "double"), "CURRENCY_ID": f("Currency", "crm_currency"),
                     "SOURCE_ID": f("Source", "crm_status"), "SOURCE_DESCRIPTION": f("Source information"),
                     "CONTACT_ID": f("Contact", "crm_contact"), "LEAD_ID": f("Lead", "crm_lead", read_only=True)},
            "contact": {"NAME": f("First name"), "LAST_NAME": f("Last name"), "POST": f("Position"),
                        "EMAIL": f("E-mail", "crm_multifield", multiple=True),
                        "PHONE": f("Phone", "crm_multifield", multiple=True)},
        }
        return await self._logged(f"crm.{entity}.fields", {}, {**common, **by_entity.get(entity, {})})

    def _merge_multi(self, record: dict[str, Any], fields: dict[str, Any]) -> None:
        """Bitrix multi-field semantics: an item with ID updates it (empty VALUE deletes it), without ID adds."""
        for key in ("EMAIL", "PHONE", "WEB"):
            if key not in fields:
                continue
            items = {str(item.get("ID")): dict(item) for item in record.get(key) or []}
            for change in fields[key] or []:
                item_id = str(change.get("ID") or "")
                if item_id and item_id in items:
                    if change.get("VALUE"):
                        items[item_id]["VALUE"] = str(change["VALUE"])
                    else:
                        items.pop(item_id)
                elif change.get("VALUE"):
                    next_id = str(max([int(i) for i in items] + [0]) + 1)
                    items[next_id] = {"ID": next_id, "VALUE_TYPE": change.get("VALUE_TYPE") or "WORK",
                                      "VALUE": str(change["VALUE"]), "TYPE_ID": key}
            record[key] = list(items.values())
            fields = {k: v for k, v in fields.items() if k != key}
        record.update(copy.deepcopy(fields))

    async def update_contact(self, contact_id: int, fields: dict[str, Any]) -> None:
        from app.modules.integrations.infrastructure.bitrix.client import BitrixError

        record = await self.store.get("contact", contact_id)
        if record is None:
            raise BitrixError("crm.contact.update", "NOT_FOUND", "Not found")
        self._merge_multi(record, fields)
        record["DATE_MODIFY"] = portal_time()
        await self.store.put("contact", contact_id, record)
        await self._logged("crm.contact.update", {"id": contact_id, "fields": fields}, True)

    async def add_contact(self, fields: dict[str, Any]) -> int:
        now = portal_time()
        record = {"NAME": "", "LAST_NAME": "", "DATE_CREATE": now, "DATE_MODIFY": now, **copy.deepcopy(fields)}
        record["EMAIL"] = _multi(fields.get("EMAIL"), "EMAIL")
        record["PHONE"] = _multi(fields.get("PHONE"), "PHONE")
        contact_id = await self.store.insert("contact", record)
        return await self._logged("crm.contact.add", {"fields": fields}, contact_id)

    async def add_deal(self, fields: dict[str, Any]) -> int:
        now = portal_time()
        stage = str(fields.get("STAGE_ID") or "NEW")
        semantic = _DEAL_SEMANTICS.get(stage.split(":")[-1]) or "P"
        record = {"TITLE": "", "CATEGORY_ID": "0", "STAGE_ID": stage, "OPPORTUNITY": "0.00", "CURRENCY_ID": "USD",
                  "DATE_CREATE": now, "DATE_MODIFY": now, "MOVED_TIME": now, **{k: copy.deepcopy(v) for k, v in fields.items()}}
        record.update({"STAGE_SEMANTIC_ID": semantic, "CLOSED": "Y" if semantic in ("S", "F") else "N",
                       "CATEGORY_ID": str(fields.get("CATEGORY_ID") or "0")})
        deal_id = await self.store.insert("deal", record)
        return await self._logged("crm.deal.add", {"fields": fields}, deal_id)

    async def move_deal_category(self, deal_id: int, category_id: int, stage_id: str) -> None:
        await self.update_deal(deal_id, {"CATEGORY_ID": str(category_id), "STAGE_ID": stage_id})
        await self._logged("crm.item.update", {"id": deal_id, "categoryId": category_id, "stageId": stage_id}, True)

    async def add_deal_category(self, name: str, sort: int) -> int:
        """Like Bitrix, a new pipeline gets its default stages (``C<id>:NEW`` … WON / LOSE)."""
        existing = await self.store.all("category")
        category_id = max([int(r.get("CATEGORY") or 0) for r in existing] + [0]) + 1
        await self.store.insert("category", {"CATEGORY": str(category_id), "name": name, "sort": str(sort)})
        entity = f"DEAL_STAGE_{category_id}"
        for status, title, order, sem in (("NEW", "New", 10, None), ("PREPARATION", "Preparation", 20, None),
                                          ("WON", "Deal won", 90, "S"), ("LOSE", "Deal lost", 100, "F")):
            await self.store.insert("status", {"ENTITY_ID": entity, "STATUS_ID": f"C{category_id}:{status}",
                                               "NAME": title, "SORT": str(order), "SEMANTICS": sem or "",
                                               "SYSTEM": "Y"})
        return await self._logged("crm.category.add", {"name": name}, category_id)

    async def update_deal_category(self, category_id: int, fields: dict[str, Any]) -> None:
        from app.modules.integrations.infrastructure.bitrix.client import BitrixError

        row = next((r for r in await self.store.all("category") if str(r.get("CATEGORY")) == str(category_id)), None)
        if row is None:
            raise BitrixError("crm.category.update", "NOT_FOUND", "Not found")
        await self.store.put("category", int(row["ID"]), {**row, **{k: str(v) for k, v in fields.items()}})
        await self._logged("crm.category.update", {"id": category_id, "fields": fields}, True)

    async def scopes(self) -> dict[str, list[str] | str]:
        return {"simulator": ["bizproc", "crm", "task", "user_brief"]}

    async def modified_since(self, entity: str, since_iso: str | None) -> list[dict[str, Any]]:
        since =datetime.fromisoformat(since_iso) if since_iso else None
        if since is not None and since.tzinfo is None:
            since = since.replace(tzinfo=UTC)
        rows = []
        for record in await self.store.all(entity):
            modified = datetime.fromisoformat(record["DATE_MODIFY"])
            if since is None or modified > since:
                rows.append(record)
        rows.sort(key=lambda r: r["DATE_MODIFY"])
        await self._logged(f"crm.{entity}.list", {"filter": {">DATE_MODIFY": since_iso}}, [r["ID"] for r in rows])
        return rows

    # ------------------------------------------------------------------ the simulated sales rep

    async def convert_lead(self, lead_id: int, *, category_id: int = 0) -> int:
        """What the Bitrix UI conversion does: a contact + a deal linked to the lead, lead -> CONVERTED."""
        lead = await self.store.get("lead", lead_id)
        if lead is None:
            raise KeyError(lead_id)
        existing = [r for r in await self.store.all("deal") if str(r.get("LEAD_ID")) == str(lead_id)]
        if existing:
            return int(existing[-1]["ID"])
        now = portal_time()
        contact_id = await self.store.insert(
            "contact",
            {"NAME": lead.get("NAME"), "LAST_NAME": lead.get("LAST_NAME"), "EMAIL": lead.get("EMAIL") or [],
             "PHONE": lead.get("PHONE") or [], "LEAD_ID": str(lead_id), "ASSIGNED_BY_ID": lead.get("ASSIGNED_BY_ID"),
             "DATE_CREATE": now, "DATE_MODIFY": now},
        )
        deal_id = await self.store.insert(
            "deal",
            {"TITLE": lead.get("TITLE") or lead.get("COMPANY_TITLE") or "", "CATEGORY_ID": str(category_id),
             "STAGE_ID": "NEW", "STAGE_SEMANTIC_ID": "P", "CLOSED": "N", "LEAD_ID": str(lead_id),
             "CONTACT_ID": str(contact_id), "ASSIGNED_BY_ID": lead.get("ASSIGNED_BY_ID"), "OPPORTUNITY": "0.00",
             "CURRENCY_ID": "USD", "DATE_CREATE": now, "DATE_MODIFY": now, "ORIGINATOR_ID": None},
        )
        await self.update_lead(lead_id, {"STATUS_ID": "CONVERTED"})
        await self._logged("crm.lead.convert (UI)", {"lead": lead_id}, {"contact": contact_id, "deal": deal_id})
        return deal_id

    async def records(self, entity: str) -> list[dict[str, Any]]:
        return await self.store.all(entity)
