"""CRM use cases: lead intake, CRM event routing and the reconciliation pass.

The CRM (Bitrix24 today, any ``CrmProvider``) is shared with the rest of eMastery, so the
journeys are scoped:
- a lead is ours when we created it (originator mastery-backend) or when the
  landing-page fallback created it (source description starts with SALES_ACADEMY_SOURCE);
- a deal is ours when it is in CRM_DEAL_CATEGORY_ID, or (with no category configured)
  when it was converted from one of our leads.
Everything else in the portal is ignored.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from app.core.config import Settings
from app.modules.integrations.domain.models import CrmEvent, CrmRecord, EntityKind, Stage, StageGroup
from app.modules.integrations.domain.models import StageSpec as CrmStageSpec
from app.modules.integrations.domain.errors import CrmRecordNotFound
from app.modules.sales.application.crm import deal_ref, int_id, lead_ref
from app.modules.sales.application.lead_sync import DELETED, sync_lead_row
from app.modules.sales.application.ports import CrmPort, WorkflowStarterPort
from app.modules.sales.domain.models import (
    LEAD_TERMINAL,
    ORIGINATOR_ID,
    BookingLead,
    resolve_deal_stage,
    resolve_lead_stage,
)

if TYPE_CHECKING:
    from app.modules.sales.infrastructure.repositories import CrmRepository

logger = logging.getLogger("app.crm.services")

SALES_ACADEMY_SOURCE = "B2B Sales Academy"
DELETED_ACTIONS = frozenset({"deleted", "ONCRMLEADDELETE"})  # neutral action; B2C rows stored the event name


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


def _is_sales_academy_lead(source_description: str | None) -> bool:
    return str(source_description or "").startswith(SALES_ACADEMY_SOURCE)


class CrmRouter:
    """Routes a CRM change to the journey that owns it (shared by webhook and reconciler)."""

    def __init__(self, repo: CrmRepository, crm: CrmPort, starter: WorkflowStarterPort, settings: Settings) -> None:
        self._repo = repo
        self._crm = crm
        self._starter = starter
        self._settings = settings

    async def route(self, entity_type: str, entity_id: int, action: str = "") -> str:
        if entity_type == "lead":
            return await self._route_lead(entity_id, deleted=action in DELETED_ACTIONS)
        return await self._route_deal(entity_id)

    async def _route_lead(self, bitrix_lead_id: int, *, deleted: bool) -> str:
        row = await self._repo.get_lead_by_bitrix(bitrix_lead_id)
        if row is not None:
            return await self._route_known_lead(row, bitrix_lead_id, deleted=deleted)
        if deleted:
            return "ignored"
        record: CrmRecord | None = await self._crm.get(lead_ref(bitrix_lead_id))
        if record is None:
            return "ignored"
        if record.originator == ORIGINATOR_ID and record.origin_id:
            # Our own lead; the webhook raced the journey storing bitrix_lead_id.
            lead_id = str(record.origin_id)
            if await self._repo.get_lead(lead_id) is not None:
                await self._starter.signal_lead_journey(lead_id)
                return "signalled"
            return "ignored"
        if not self._settings.crm_adopt_bitrix_leads or not _is_sales_academy_lead(record.source_description):
            return "ignored"
        email, phone = record.email, record.phone
        twin = await self._repo.find_recent_lead(email=email, phone=phone)
        if twin is not None and twin["bitrix_lead_id"] != bitrix_lead_id:
            # The landing page fell back to the CRM although the backend had stored the lead
            # (e.g. it failed after committing): never run a second journey for one person.
            await self._crm.add_note(
                lead_ref(bitrix_lead_id),
                f"نسخة مكررة من العميل المحتمل #{twin['bitrix_lead_id'] or '—'} (Duplicate fallback lead — no automation).",
            )
            return "ignored"
        adopted, _ = await self._repo.adopt_bitrix_lead(
            bitrix_lead_id,
            {
                # "bitrix" = born in the CRM (value kept: segmentation and AC tags read it).
                "source": "fallback" if "fallback" in str(record.source_description) else "bitrix",
                "company": record.company or record.title,
                "full_name": record.full_name or None,
                "email": email,
                "phone": phone,
                "country_code": record.country_code,
                "assigned_user_id": int_id(record.assignee_id),
                "utm_source": record.utm.get("utm_source"),
                "utm_medium": record.utm.get("utm_medium"),
                "utm_campaign": record.utm.get("utm_campaign"),
            },
        )
        await self._starter.signal_lead_journey(str(adopted["lead_id"]))
        return "signalled"

    async def _route_known_lead(self, row: dict[str, Any], bitrix_lead_id: int, *, deleted: bool) -> str:
        """Copy the rep's edit onto our row first (lead_sync.py), then wake the journey. A deleted
        lead only wakes a journey that is still open (it stops itself); it never starts one."""
        lead_id = str(row["lead_id"])
        if row.get("status") == DELETED:
            return "ignored"
        record = None if deleted else await self._get_or_none(lead_ref(bitrix_lead_id))
        await sync_lead_row(self._repo, row, record)
        if record is None:
            wake = getattr(self._starter, "wake_lead_journey", None)
            if wake is not None:
                await wake(lead_id)
            return "signalled"
        await self._starter.signal_lead_journey(lead_id)
        return "signalled"

    async def _get_or_none(self, entity_ref: Any) -> CrmRecord | None:
        try:
            return await self._crm.get(entity_ref)
        except CrmRecordNotFound:
            return None

    async def _route_deal(self, bitrix_deal_id: int) -> str:
        from app.modules.sales.application.company_pages import CompanyPageService, pages_on

        if pages_on(self._settings):
            # Before the journey reacts, so the proposal / welcome email finds the page link.
            await CompanyPageService(self._repo, self._crm, self._settings).on_deal_event(bitrix_deal_id)
        if self._settings.crm_deal_category_id is None:
            # Without a dedicated pipeline only deals converted from our leads are tracked.
            execution = await self._repo.get_execution(f"crm-deal-{bitrix_deal_id}")
            linked = await self._repo.get_lead_by_deal(bitrix_deal_id)
            if execution is None and linked is None:
                record = await self._crm.get(deal_ref(bitrix_deal_id))
                source_lead = int_id(record.lead_id) if record else None
                if source_lead is None or await self._repo.get_lead_by_bitrix(source_lead) is None:
                    return "ignored"
        await self._starter.signal_deal_journey(bitrix_deal_id)
        return "signalled"


class CrmEventService:
    """Stores a normalised CRM webhook (deduped by the provider's key), then routes it."""

    def __init__(self, repo: CrmRepository, router: CrmRouter) -> None:
        self._repo = repo
        self._router = router

    async def receive(self, event: CrmEvent) -> str:
        if event.ref.kind == EntityKind.CONTACT:
            return await self._contact(event)
        entity_type, entity_id = event.ref.kind.value, int(event.ref.id)
        event_id = await self._repo.record_event(
            source=event.source or "crm",
            event_type=event.name or event.action,
            entity_type=entity_type,
            entity_id=entity_id,
            dedupe_key=event.key,
            payload=dict(event.raw),
        )
        if event_id is None:
            return "duplicate"
        try:
            status = await self._router.route(entity_type, entity_id, event.action)
        except Exception as exc:  # noqa: BLE001 - kept as 'failed'; the reconciler retries it
            logger.exception("crm_event_route_failed", extra={"event": event.name, "entity_id": entity_id})
            await self._repo.mark_event(event_id, "failed", str(exc))
            return "queued"
        await self._repo.mark_event(event_id, status)
        return status


    async def _contact(self, event: CrmEvent) -> str:
        """Contact edits reach the lead row; never retried by the reconciler (no journey to route)."""
        from app.modules.sales.application.lead_sync import sync_contact

        crm = getattr(self._router, "_crm", None)
        if event.action != "updated" or crm is None:
            return "ignored"
        event_id = await self._repo.record_event(
            source=event.source or "crm", event_type=event.name or event.action, entity_type="contact",
            entity_id=int(event.ref.id), dedupe_key=event.key, payload=dict(event.raw),
        )
        if event_id is None:
            return "duplicate"
        try:
            changed = await sync_contact(self._repo, crm, event.ref.id)
        except Exception as exc:  # noqa: BLE001 - the next lead sync copies it anyway
            logger.warning("crm_contact_sync_failed", extra={"contact_id": event.ref.id, "error": str(exc)[:200]})
            await self._repo.mark_event(event_id, "ignored", str(exc)[:1000])
            return "ignored"
        status = "signalled" if changed else "ignored"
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

        stats["leads"] = await self._poll("lead")
        stats["deals"] = await self._poll("deal")
        stats["swept_deleted"] = await self._sweep_if_due()
        return stats

    async def _sweep_if_due(self) -> int:
        """Deletes never show up in the change poll, and a missed delete webhook would keep a
        deleted lead in every list and count. So every CRM_LEAD_SWEEP_MINUTES the reconciler
        re-reads each open lead from the CRM (``sweep_leads``)."""
        minutes = self._settings.crm_lead_sweep_minutes
        if minutes <= 0:
            return 0
        now = datetime.now(UTC).replace(tzinfo=None)
        last = await self._repo.get_cursor(SWEEP_CURSOR)
        if last is not None and now - last < timedelta(minutes=minutes):
            return 0
        await self._repo.set_cursor(SWEEP_CURSOR, now)
        result = await sweep_leads(self._repo, self._crm, self._starter)
        return result["deleted"]

    async def _poll(self, entity: str) -> int:
        cursor = await self._repo.get_cursor(entity)
        if cursor is None:
            cursor = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=1)
        rows = await self._crm.changed_since(EntityKind(entity), cursor.replace(tzinfo=UTC))
        mapping = await self._repo.stage_map(entity)
        touched = 0
        newest = cursor
        for change in rows:
            entity_id = int(change.ref.id)
            modified = _parse_modified(change.modified_at)
            if modified and modified > newest:
                newest = modified
            if entity == "lead":
                row = await self._repo.get_lead_by_bitrix(entity_id)
                stage = resolve_lead_stage(change.status, mapping)
                if row is None:
                    if not _is_sales_academy_lead(change.source_description):
                        continue
                elif (stage.value if stage else None) == row["stage"] and row["stage"] in _TERMINAL_LEAD_STAGES:
                    continue
                # An open journey wakes on any change, not only a status change: a booked or moved
                # meeting only changes the appointment field. The journey re-reads the CRM and
                # ignores changes that do not matter, so a wake never repeats a message.
            else:
                execution = await self._repo.get_execution(f"crm-deal-{entity_id}")
                if execution is not None:
                    stage = resolve_deal_stage(change.status, mapping)
                    if change.status == execution["bitrix_stage_id"] or (
                        stage is not None and stage.value == execution["stage"]
                    ):
                        continue
                elif self._settings.crm_deal_category_id is not None and (
                    int(change.pipeline) if str(change.pipeline or "").isdigit() else 0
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


SWEEP_CURSOR = "lead_sweep"  # crm.sync_cursor.entity_type is NVARCHAR(10)


async def sweep_leads(
    repo: CrmRepository, crm: CrmPort, starter: WorkflowStarterPort, *, limit: int = 1000
) -> dict[str, Any]:
    """Re-read every open Sales Academy lead from the CRM and copy what changed there: a lead the
    rep deleted becomes ``deleted`` (gone from lists and counts, its journey stops), an edited
    name / email / phone / company / status / rep is copied. Reads only our own leads."""
    stats: dict[str, Any] = {"checked": 0, "deleted": 0, "updated": 0, "errors": 0, "deleted_leads": []}
    for row in await repo.leads_to_sweep(limit=limit):
        try:
            record = await crm.get(lead_ref(int(row["bitrix_lead_id"])))
        except CrmRecordNotFound:
            record = None
        except Exception:  # noqa: BLE001  - a CRM hiccup never marks a lead deleted
            logger.exception("crm_sweep_read_failed", extra={"lead_id": str(row["lead_id"])})
            stats["errors"] += 1
            continue
        stats["checked"] += 1
        changes = await sync_lead_row(repo, row, record)
        if record is None:
            stats["deleted"] += 1
            stats["deleted_leads"].append(
                {"lead_id": str(row["lead_id"]), "bitrix_lead_id": row["bitrix_lead_id"], "name": row.get("full_name")}
            )
            wake = getattr(starter, "wake_lead_journey", None)
            if wake is not None:
                try:
                    await wake(str(row["lead_id"]))
                except Exception:  # noqa: BLE001
                    logger.exception("crm_sweep_wake_failed", extra={"lead_id": str(row["lead_id"])})
        elif changes:
            stats["updated"] += 1
    if stats["deleted"] or stats["updated"]:
        logger.info("crm_lead_sweep", extra={k: v for k, v in stats.items() if k != "deleted_leads"})
    return stats


_TERMINAL_LEAD_STAGES = frozenset(stage.value for stage in LEAD_TERMINAL)


def _parse_modified(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value))
        except ValueError:
            return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


# =========================================================================== stage map


_GROUP_SEMANTICS = {StageGroup.WON: "S", StageGroup.LOST: "F"}


def _stage_semantics(stage: Stage) -> str | None:
    """Stored in crm.stage_map as S (won) / F (lost) / NULL (open), like the B2C backend."""
    return _GROUP_SEMANTICS.get(stage.group)


async def sync_stage_map(repo: "CrmRepository", crm: CrmPort, *, sales_category_id: int | None = 0) -> int:
    """Pull lead statuses and every deal pipeline's stages; keep admin-confirmed keys.

    Only the sales pipeline gets guessed sales meanings: other pipelines (Customer Success,
    B2C) are synced for reference with no key, so their stages never trigger sales actions.
    """
    from app.modules.sales.domain.models import guess_semantic_key

    count = 0
    lead_stages = await crm.list_stages(EntityKind.LEAD)
    await repo.prune_stages(entity_type="lead", category_id=0, keep=[stage.id for stage in lead_stages])
    for stage in lead_stages:
        semantics = _stage_semantics(stage)
        await repo.upsert_stage(
            entity_type="lead",
            bitrix_stage_id=stage.id,
            category_id=0,
            name=stage.name,
            semantics=semantics,
            sort_order=stage.sort,
            guessed_key=guess_semantic_key("lead", stage.id, stage.name, semantics),
        )
        count += 1
    categories = {0}
    for pipeline in await crm.list_pipelines():
        if str(pipeline.id).isdigit():
            categories.add(int(pipeline.id))
    for category_id in sorted(categories):
        deal_stages = await crm.list_stages(EntityKind.DEAL, str(category_id))
        await repo.prune_stages(entity_type="deal", category_id=category_id, keep=[stage.id for stage in deal_stages])
        for stage in deal_stages:
            semantics = _stage_semantics(stage)
            await repo.upsert_stage(
                entity_type="deal",
                bitrix_stage_id=stage.id,
                category_id=category_id,
                name=stage.name,
                semantics=semantics,
                sort_order=stage.sort,
                guessed_key=(
                    guess_semantic_key("deal", stage.id, stage.name, semantics)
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
    pipeline = str(category_id)
    existing = await crm.list_stages(EntityKind.DEAL, pipeline)
    report: list[dict[str, Any]] = []
    resolved: dict[str, str] = {}
    for spec in specs:
        # Stage ids outside the default pipeline carry the pipeline prefix (Bitrix: C<n>:).
        wanted_id = spec.status_id if category_id == 0 else f"C{category_id}:{spec.status_id}"
        match = next(
            (
                stage
                for stage in existing
                if stage.id == wanted_id or _normalized_name(stage.name) == _normalized_name(spec.name)
            ),
            None,
        )
        if match is not None:
            resolved[match.id] = spec.semantic_key
            report.append({"name": spec.name, "status_id": match.id, "action": "exists"})
            continue
        if dry_run:
            report.append({"name": spec.name, "status_id": wanted_id, "action": "would_create", "sort": spec.sort})
            continue
        await crm.ensure_stage(
            EntityKind.DEAL,
            CrmStageSpec(id=spec.status_id, name=spec.name, sort=spec.sort, pipeline=pipeline, color=spec.color),
        )
        resolved[wanted_id] = spec.semantic_key
        report.append({"name": spec.name, "status_id": wanted_id, "action": "created", "sort": spec.sort})
        logger.info("crm_deal_stage_created", extra={"status_id": wanted_id, "category_id": category_id})
    if not dry_run:
        await sync_stage_map(repo, crm, sales_category_id=category_id)
        for status_id, key in resolved.items():
            await repo.set_stage_key(entity_type="deal", bitrix_stage_id=status_id, semantic_key=key)
    return {"pipeline": pipeline, "dry_run": dry_run, "stages": report}
