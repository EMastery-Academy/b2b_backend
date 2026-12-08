"""CRM use cases: lead intake, Bitrix event routing and the reconciliation pass.

Bitrix24 is shared with the rest of eMastery, so the journeys are scoped:
- a lead is ours when we created it (ORIGINATOR_ID=mastery-backend) or when the
  landing-page fallback created it (SOURCE_DESCRIPTION starts with SALES_ACADEMY_SOURCE);
- a deal is ours when it is in CRM_DEAL_CATEGORY_ID, or (with no category configured)
  when it was converted from one of our leads.
Everything else in the portal is ignored.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl

from app.core.config import Settings
from app.modules.sales.application.ports import CrmPort, WorkflowStarterPort
from app.modules.sales.domain.models import (
    LEAD_TERMINAL,
    ORIGINATOR_ID,
    BookingLead,
    first_value,
    resolve_deal_stage,
    resolve_lead_stage,
)

if TYPE_CHECKING:
    from app.modules.sales.infrastructure.repositories import CrmRepository

logger = logging.getLogger("app.crm.services")

SALES_ACADEMY_SOURCE = "B2B Sales Academy"
LEAD_EVENTS = {"ONCRMLEADADD", "ONCRMLEADUPDATE", "ONCRMLEADDELETE"}
DEAL_EVENTS = {"ONCRMDEALADD", "ONCRMDEALUPDATE", "ONCRMDEALDELETE", "ONCRMDEALMOVETOCATEGORY"}


# =========================================================================== intake


@dataclass(frozen=True)
class IntakeResult:
    lead_id: str
    created: bool
    workflow_started: bool


class LeadIntakeService:
    def __init__(self, repo: CrmRepository, starter: WorkflowStarterPort | None, settings: Settings) -> None:
        self._repo = repo
        self._starter = starter
        self._settings = settings

    async def submit(self, lead: BookingLead, *, idempotency_key: str | None, payload: dict[str, Any]) -> IntakeResult:
        row, created = await self._repo.create_lead(lead, idempotency_key=idempotency_key, payload=payload)
        lead_id = str(row["lead_id"])
        started = False
        if self._settings.crm_enabled and self._starter is not None and row["status"] == "pending_start":
            try:
                await self._starter.start_lead_journey(lead_id)
                await self._repo.update_lead(lead_id, status="running")
                started = True
            except Exception:  # noqa: BLE001 - the reconciler starts it later
                logger.exception("crm_lead_workflow_start_failed", extra={"lead_id": lead_id})
        return IntakeResult(lead_id=lead_id, created=created, workflow_started=started)


# =========================================================================== webhook


class InvalidBitrixEvent(ValueError):
    pass


class UnauthorizedBitrixEvent(PermissionError):
    pass


@dataclass(frozen=True)
class BitrixEvent:
    event: str
    entity_type: str  # lead | deal
    entity_id: int
    ts: str
    domain: str
    token: str
    raw: dict[str, Any]

    @property
    def dedupe_key(self) -> str:
        return hashlib.sha256(f"bitrix:{self.event}:{self.entity_id}:{self.ts}".encode()).hexdigest()


def parse_bitrix_event(body: bytes, content_type: str) -> BitrixEvent:
    """Bitrix posts form-encoded ``data[FIELDS][ID]=…&auth[application_token]=…``; JSON is accepted too."""
    if "application/json" in (content_type or ""):
        try:
            payload = json.loads(body or b"{}")
        except ValueError as exc:
            raise InvalidBitrixEvent("invalid JSON") from exc
        if not isinstance(payload, dict):
            raise InvalidBitrixEvent("invalid payload")
        flat = {
            "event": payload.get("event"),
            "ts": payload.get("ts"),
            "id": ((payload.get("data") or {}).get("FIELDS") or {}).get("ID"),
            "token": (payload.get("auth") or {}).get("application_token"),
            "domain": (payload.get("auth") or {}).get("domain"),
        }
        raw = payload
    else:
        pairs = dict(parse_qsl((body or b"").decode("utf-8", "replace"), keep_blank_values=True))
        flat = {
            "event": pairs.get("event"),
            "ts": pairs.get("ts"),
            "id": pairs.get("data[FIELDS][ID]"),
            "token": pairs.get("auth[application_token]"),
            "domain": pairs.get("auth[domain]"),
        }
        raw = {key: value for key, value in pairs.items() if not key.startswith("auth[")}
    event = str(flat["event"] or "").upper()
    if event in LEAD_EVENTS:
        entity_type = "lead"
    elif event in DEAL_EVENTS:
        entity_type = "deal"
    else:
        raise InvalidBitrixEvent(f"unsupported event {event or '-'}")
    entity_id = str(flat["id"] or "")
    if not entity_id.isdigit():
        raise InvalidBitrixEvent("missing entity id")
    if isinstance(raw, dict) and "auth" in raw:
        raw = {key: value for key, value in raw.items() if key != "auth"}
    return BitrixEvent(
        event=event,
        entity_type=entity_type,
        entity_id=int(entity_id),
        ts=str(flat["ts"] or ""),
        domain=str(flat["domain"] or ""),
        token=str(flat["token"] or ""),
        raw=raw,
    )


def verify_bitrix_event(event: BitrixEvent, settings: Settings) -> None:
    expected = settings.bitrix24_outbound_token or ""
    if not expected or not hmac.compare_digest(event.token.encode(), expected.encode()):
        raise UnauthorizedBitrixEvent("invalid application token")
    if settings.bitrix24_domain and event.domain and event.domain.lower() != settings.bitrix24_domain.lower():
        raise UnauthorizedBitrixEvent("unexpected portal domain")


def _is_sales_academy_lead(record: dict[str, Any]) -> bool:
    return str(record.get("SOURCE_DESCRIPTION") or "").startswith(SALES_ACADEMY_SOURCE)


class CrmRouter:
    """Routes a Bitrix change to the journey that owns it (shared by webhook and reconciler)."""

    def __init__(self, repo: CrmRepository, crm: CrmPort, starter: WorkflowStarterPort, settings: Settings) -> None:
        self._repo = repo
        self._crm = crm
        self._starter = starter
        self._settings = settings

    async def route(self, entity_type: str, entity_id: int, event: str = "") -> str:
        if entity_type == "lead":
            return await self._route_lead(entity_id, deleted=event == "ONCRMLEADDELETE")
        return await self._route_deal(entity_id)

    async def _route_lead(self, bitrix_lead_id: int, *, deleted: bool) -> str:
        row = await self._repo.get_lead_by_bitrix(bitrix_lead_id)
        if row is not None:
            await self._starter.signal_lead_journey(str(row["lead_id"]))
            return "signalled"
        if deleted:
            return "ignored"
        record = await self._crm.get_lead(bitrix_lead_id)
        if record is None:
            return "ignored"
        if record.get("ORIGINATOR_ID") == ORIGINATOR_ID and record.get("ORIGIN_ID"):
            # Our own lead; the webhook raced the journey storing bitrix_lead_id.
            lead_id = str(record["ORIGIN_ID"])
            if await self._repo.get_lead(lead_id) is not None:
                await self._starter.signal_lead_journey(lead_id)
                return "signalled"
            return "ignored"
        if not self._settings.crm_adopt_bitrix_leads or not _is_sales_academy_lead(record):
            return "ignored"
        email, phone = first_value(record, "EMAIL"), first_value(record, "PHONE")
        twin = await self._repo.find_recent_lead(email=email, phone=phone)
        if twin is not None and twin["bitrix_lead_id"] != bitrix_lead_id:
            # The landing page fell back to Bitrix although the backend had stored the lead
            # (e.g. it failed after committing): never run a second journey for one person.
            await self._crm.add_comment(
                entity_type="lead",
                entity_id=bitrix_lead_id,
                text=f"نسخة مكررة من العميل المحتمل #{twin['bitrix_lead_id'] or '—'} (Duplicate fallback lead — no automation).",
            )
            return "ignored"
        adopted, _ = await self._repo.adopt_bitrix_lead(
            bitrix_lead_id,
            {
                "source": "fallback" if "fallback" in str(record.get("SOURCE_DESCRIPTION")) else "bitrix",
                "company": record.get("COMPANY_TITLE") or record.get("TITLE"),
                "full_name": " ".join(filter(None, [record.get("NAME"), record.get("LAST_NAME")])) or None,
                "email": email,
                "phone": phone,
                "country_code": (record.get("ADDRESS_COUNTRY_CODE") or None),
                "assigned_user_id": int(record["ASSIGNED_BY_ID"]) if str(record.get("ASSIGNED_BY_ID") or "").isdigit() else None,
                "utm_source": record.get("UTM_SOURCE"),
                "utm_medium": record.get("UTM_MEDIUM"),
                "utm_campaign": record.get("UTM_CAMPAIGN"),
            },
        )
        await self._starter.signal_lead_journey(str(adopted["lead_id"]))
        return "signalled"

    async def _route_deal(self, bitrix_deal_id: int) -> str:
        if self._settings.crm_deal_category_id is None:
            # Without a dedicated pipeline only deals converted from our leads are tracked.
            execution = await self._repo.get_execution(f"crm-deal-{bitrix_deal_id}")
            linked = await self._repo.get_lead_by_deal(bitrix_deal_id)
            if execution is None and linked is None:
                record = await self._crm.get_deal(bitrix_deal_id)
                lead_ref = str((record or {}).get("LEAD_ID") or "")
                if not lead_ref.isdigit() or await self._repo.get_lead_by_bitrix(int(lead_ref)) is None:
                    return "ignored"
        await self._starter.signal_deal_journey(bitrix_deal_id)
        return "signalled"


class BitrixEventService:
    def __init__(self, repo: CrmRepository, router: CrmRouter) -> None:
        self._repo = repo
        self._router = router

    async def receive(self, event: BitrixEvent) -> str:
        event_id = await self._repo.record_event(
            source="bitrix24",
            event_type=event.event,
            entity_type=event.entity_type,
            entity_id=event.entity_id,
            dedupe_key=event.dedupe_key,
            payload=event.raw,
        )
        if event_id is None:
            return "duplicate"
        try:
            status = await self._router.route(event.entity_type, event.entity_id, event.event)
        except Exception as exc:  # noqa: BLE001 - kept as 'failed'; the reconciler retries it
            logger.exception("crm_event_route_failed", extra={"event": event.event, "entity_id": event.entity_id})
            await self._repo.mark_event(event_id, "failed", str(exc))
            return "queued"
        await self._repo.mark_event(event_id, status)
        return status


# =========================================================================== reconciliation


class CrmReconciler:
    """Safety net for lost webhooks and failed starts. Runs every CRM_RECONCILE_INTERVAL_SECONDS."""

    def __init__(self, repo: CrmRepository, crm: CrmPort, starter: WorkflowStarterPort, settings: Settings) -> None:
        self._repo = repo
        self._crm = crm
        self._starter = starter
        self._settings = settings
        self._router = CrmRouter(repo, crm, starter, settings)

    async def run_once(self) -> dict[str, int]:
        stats = {"started": 0, "retried": 0, "leads": 0, "deals": 0}
        for row in await self._repo.leads_pending_start(older_than_seconds=30):
            try:
                await self._starter.start_lead_journey(str(row["lead_id"]))
                await self._repo.update_lead(row["lead_id"], status="running")
                stats["started"] += 1
            except Exception:  # noqa: BLE001
                logger.exception("crm_reconcile_start_failed", extra={"lead_id": str(row["lead_id"])})

        for event in await self._repo.events_to_retry():
            try:
                status = await self._router.route(event["entity_type"], int(event["entity_id"]), event["event_type"])
                await self._repo.mark_event(str(event["event_id"]), status)
                stats["retried"] += 1
            except Exception as exc:  # noqa: BLE001
                await self._repo.mark_event(str(event["event_id"]), "failed", str(exc))

        if hasattr(self._starter, "start_marketing"):
            from app.modules.sales.application.marketing_automations import retry_pending_starts

            try:
                marketing = await retry_pending_starts(self._repo, self._settings, self._starter)
            except Exception:  # noqa: BLE001
                logger.exception("crm_reconcile_marketing_failed")
                marketing = 0
            if marketing:
                stats["marketing"] = marketing

        stats["leads"] = await self._poll("lead")
        stats["deals"] = await self._poll("deal")
        return stats

    async def _poll(self, entity: str) -> int:
        cursor = await self._repo.get_cursor(entity)
        if cursor is None:
            cursor = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=1)
        rows = await self._crm.modified_since(entity, cursor.replace(tzinfo=UTC).isoformat())
        mapping = await self._repo.stage_map(entity)
        touched = 0
        newest = cursor
        for record in rows:
            entity_id = int(record["ID"])
            modified = _parse_modified(record.get("DATE_MODIFY"))
            if modified and modified > newest:
                newest = modified
            if entity == "lead":
                row = await self._repo.get_lead_by_bitrix(entity_id)
                stage = resolve_lead_stage(record.get("STATUS_ID"), mapping)
                if row is None:
                    if not _is_sales_academy_lead(record):
                        continue
                elif (stage.value if stage else None) == row["stage"] and row["stage"] in _TERMINAL_LEAD_STAGES:
                    continue
                # An open journey wakes on any change, not only a status change: a booked or moved
                # meeting only changes the appointment field. The journey re-reads Bitrix and
                # ignores changes that do not matter, so a wake never repeats a message.
            else:
                execution = await self._repo.get_execution(f"crm-deal-{entity_id}")
                if execution is not None:
                    stage = resolve_deal_stage(record.get("STAGE_ID"), mapping)
                    if record.get("STAGE_ID") == execution["bitrix_stage_id"] or (
                        stage is not None and stage.value == execution["stage"]
                    ):
                        continue
                elif self._settings.crm_deal_category_id is not None and int(
                    record.get("CATEGORY_ID") or 0
                ) != self._settings.crm_deal_category_id:
                    continue
            try:
                await self._router.route(entity, entity_id)
                touched += 1
            except Exception:  # noqa: BLE001
                logger.exception("crm_reconcile_route_failed", extra={"entity": entity, "id": entity_id})
        if newest > cursor:
            await self._repo.set_cursor(entity, newest)
        return touched


_TERMINAL_LEAD_STAGES = frozenset(stage.value for stage in LEAD_TERMINAL)


def _parse_modified(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


# =========================================================================== stage map


def _semantics(row: dict[str, Any]) -> str | None:
    value = row.get("SEMANTICS") or (row.get("EXTRA") or {}).get("SEMANTICS")
    return {"success": "S", "failure": "F", "process": None, "S": "S", "F": "F"}.get(str(value or ""), None)


async def sync_stage_map(repo: "CrmRepository", crm: CrmPort, *, sales_category_id: int | None = 0) -> int:
    """Pull lead statuses and every deal pipeline's stages; keep admin-confirmed keys.

    Only the sales pipeline gets guessed sales meanings: other pipelines (Customer Success,
    B2C) are synced for reference with no key, so their stages never trigger sales actions.
    """
    from app.modules.sales.domain.models import guess_semantic_key

    count = 0
    for row in await crm.list_statuses("STATUS"):
        name = str(row.get("NAME") or "")
        semantics = _semantics(row)
        await repo.upsert_stage(
            entity_type="lead",
            bitrix_stage_id=str(row["STATUS_ID"]),
            category_id=0,
            name=name,
            semantics=semantics,
            sort_order=int(row.get("SORT") or 0),
            guessed_key=guess_semantic_key("lead", str(row["STATUS_ID"]), name, semantics),
        )
        count += 1
    categories = {0}
    for category in await crm.list_deal_categories():
        if str(category.get("id", "")).isdigit():
            categories.add(int(category["id"]))
    for category_id in sorted(categories):
        entity_id = "DEAL_STAGE" if category_id == 0 else f"DEAL_STAGE_{category_id}"
        for row in await crm.list_statuses(entity_id):
            name = str(row.get("NAME") or "")
            semantics = _semantics(row)
            await repo.upsert_stage(
                entity_type="deal",
                bitrix_stage_id=str(row["STATUS_ID"]),
                category_id=category_id,
                name=name,
                semantics=semantics,
                sort_order=int(row.get("SORT") or 0),
                guessed_key=(
                    guess_semantic_key("deal", str(row["STATUS_ID"]), name, semantics)
                    if sales_category_id is None or category_id == sales_category_id
                    else None
                ),
            )
            count += 1
    return count


# =========================================================================== stage setup


@dataclass(frozen=True)
class StageSpec:
    status_id: str
    name: str
    sort: int
    color: str
    semantic_key: str


# Sales-pipeline stages the journeys need that the portal did not have. SORT places them:
# New Deal (30) -> تم الاجتماع (35) -> Draft proposal (40) -> Sent/Follow up (50) -> متردد (55).
SALES_STAGES_TO_ENSURE: tuple[StageSpec, ...] = (
    StageSpec("UC_MTGHELD", "تم الاجتماع", 35, "#2FC6F6", "meeting_held"),
    StageSpec("UC_HESITANT", "متردد / نيرتشر", 55, "#FFA900", "hesitant"),
)


def _normalized_name(value: Any) -> str:
    return " ".join(str(value or "").replace("/", " ").split()).casefold()


async def ensure_deal_stages(
    repo: "CrmRepository",
    crm: CrmPort,
    *,
    category_id: int = 0,
    dry_run: bool = False,
    specs: tuple[StageSpec, ...] = SALES_STAGES_TO_ENSURE,
) -> dict[str, Any]:
    """Create the missing sales stages (matched by id or name, so re-running creates nothing),
    re-sync the stage map and pin their semantic keys. ``dry_run`` only reports."""
    entity_id = "DEAL_STAGE" if category_id == 0 else f"DEAL_STAGE_{category_id}"
    existing = await crm.list_statuses(entity_id)
    report: list[dict[str, Any]] = []
    resolved: dict[str, str] = {}
    for spec in specs:
        wanted_id = spec.status_id if category_id == 0 else f"C{category_id}:{spec.status_id}"
        match = next(
            (
                row
                for row in existing
                if str(row.get("STATUS_ID")) == wanted_id or _normalized_name(row.get("NAME")) == _normalized_name(spec.name)
            ),
            None,
        )
        if match is not None:
            resolved[str(match["STATUS_ID"])] = spec.semantic_key
            report.append({"name": spec.name, "status_id": match["STATUS_ID"], "action": "exists"})
            continue
        if dry_run:
            report.append({"name": spec.name, "status_id": wanted_id, "action": "would_create", "sort": spec.sort})
            continue
        await crm.add_status(
            {"ENTITY_ID": entity_id, "STATUS_ID": wanted_id, "NAME": spec.name, "SORT": spec.sort, "COLOR": spec.color}
        )
        resolved[wanted_id] = spec.semantic_key
        report.append({"name": spec.name, "status_id": wanted_id, "action": "created", "sort": spec.sort})
        logger.info("crm_deal_stage_created", extra={"status_id": wanted_id, "category_id": category_id})
    if not dry_run:
        await sync_stage_map(repo, crm, sales_category_id=category_id)
        for status_id, key in resolved.items():
            await repo.set_stage_key(entity_type="deal", bitrix_stage_id=status_id, semantic_key=key)
    return {"entity_id": entity_id, "dry_run": dry_run, "stages": report}
