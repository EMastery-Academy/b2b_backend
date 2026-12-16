"""Admin use cases on leads and CRM records, shared by the REST routes and the AI tools (parity).

**Manual lead tags** (``crm.lead_tags``, subject ``lead:<id>``). Admins (or an AI client acting for
one) may tag a lead with an ``area:value`` tag in the same shape the marketing flows trigger on
(``campaign:ramadan``, ``interest:ai``). Adding one publishes a ``sales.milestone`` with that tag,
so marketing records it on the contact (which starts flows with a ``tag_added`` trigger) and
mirrors it to ActiveCampaign, exactly like a journey milestone. Tags the system owns are refused:
the SA-* journey milestones and the families derived from booking answers, events, forms and
behaviour (``time:``, ``plan:``, ``role:``, ``stage:``, ``evt:`` …). Removing a manual tag only
removes it from the lead (the marketing contact and ActiveCampaign keep it).

**Sales Academy CRM records.** The CRM (Bitrix24) is shared with other live campaigns, so every
read and write here is limited to Sales Academy records: a lead the backend created or adopted
(its ``crm.leads`` row, our originator, or the Sales Academy source), and a deal in the Sales
Academy pipeline (``CRM_DEAL_CATEGORY_ID``) or, with no pipeline configured, one converted from
our leads. Anything else answers ``OutOfScopeError`` without revealing the record.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import asdict, is_dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any

from app.core.config import Settings
from app.core.errors import DomainError, NotFoundError, ValidationError
from app.modules.integrations.application.ports import CrmAdmin, CrmProvider
from app.modules.integrations.domain.conventions import ORIGINATOR_ID
from app.modules.integrations.domain.errors import CrmCapabilityUnavailable
from app.modules.integrations.domain.models import (
    CrmRecord,
    EntityKind,
    EntityRef,
    RecordChanges,
    StageGroup,
    TaskDraft,
)
from app.modules.sales.application.crm import int_id, ref
from app.modules.sales.application.services import SALES_ACADEMY_SOURCE
from app.modules.sales.domain.dashboard import SEGMENT_TAG_GROUPS

MILESTONE_EVENT = "sales.milestone"

# Same shape the flow builder accepts for `tag_added` triggers (marketing/domain/flows.py).
TAG_PATTERN = re.compile(r"^[a-z0-9_-]{1,30}:[a-z0-9_.-]{1,60}$")
# Tag families the system writes; an admin can never add or remove them by hand.
RESERVED_TAG_AREAS: tuple[str, ...] = tuple(sorted({
    *SEGMENT_TAG_GROUPS,  # booking answers: time plan role sector pain src geo stage committee email
    "beh", "evt", "form", "invite", "visitor", "flow", "list", "ac", "milestone", "lead", "db", "sendpulse",
}))
RESERVED_TAG_PREFIXES: tuple[str, ...] = ("SA-",)


CONVERTED_STATUS = "CONVERTED"  # Bitrix's converted-lead status ("Good Lead" on this portal)
COLOR = re.compile(r"^#[0-9A-Fa-f]{6}$")
# The CRM's own stages (Bitrix refuses or breaks without them); deal ids may carry "C<n>:".
SYSTEM_STAGES = frozenset({"NEW", "CONVERTED", "JUNK", "WON", "LOSE", "PREPARATION"})
# Inbound webhook scopes the backend needs: scope -> names that satisfy it.
REQUIRED_SCOPES: dict[str, frozenset[str]] = {
    "crm": frozenset({"crm"}),
    "user_brief": frozenset({"user_brief", "user", "user_basic"}),
    "task": frozenset({"task", "tasks"}),
    "bizproc": frozenset({"bizproc"}),
}
# Outbound webhook events the backend handles (Bitrix: Developer resources -> Outbound webhook).
OUTBOUND_EVENTS: dict[str, str] = {
    "ONCRMLEADADD": "new leads are adopted into a journey",
    "ONCRMLEADUPDATE": "status moves, edits and the No Answer ladder",
    "ONCRMLEADDELETE": "deleted leads leave every list and count",
    "ONCRMDEALADD": "converted deals start the deal journey",
    "ONCRMDEALUPDATE": "deal stage moves and edits",
    "ONCRMDEALDELETE": "deleted deals stop their journey",
    "ONCRMDEALMOVETOCATEGORY": "deals moved to another pipeline",
    "ONCRMCONTACTUPDATE": "contact edits (name, email, phone) reach the lead",
}


class OutOfScopeError(DomainError):
    """Not a Sales Academy record: the CRM is shared with other campaigns."""


# =========================================================================== manual lead tags


def check_manual_tag(tag: str) -> str:
    """Normalise and validate a manual tag; raises ValidationError for system or malformed tags."""
    value = (tag or "").strip()
    if any(value.upper().startswith(prefix.upper()) for prefix in RESERVED_TAG_PREFIXES):
        raise ValidationError(f"{value} is a journey milestone tag (SA-*): only the journeys set it")
    value = value.lower()
    if not TAG_PATTERN.match(value):
        raise ValidationError("A tag is `area:value` in lowercase letters, digits, _ . - (e.g. campaign:ramadan)")
    area = value.split(":", 1)[0]
    if area in RESERVED_TAG_AREAS:
        raise ValidationError(
            f"`{area}:` tags are set by the system (booking answers, events, forms); use another area")
    return value


def _jsonable(row: dict[str, Any] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in (row or {}).items():
        if value is None or isinstance(value, (str, int, float, bool)):
            out[key] = value
        elif isinstance(value, datetime):
            out[key] = value.isoformat()
        else:
            out[key] = str(value)
    return out


class LeadTagService:
    """Add / remove manual tags on one lead (``crm.lead_tags``)."""

    def __init__(self, repo: Any, settings: Settings) -> None:
        self._repo = repo
        self._settings = settings

    async def _lead(self, lead_id: Any) -> dict[str, Any]:
        row = await self._repo.get_lead(lead_id)
        if row is None:
            raise NotFoundError("Lead not found")
        return row

    async def tags(self, lead_id: Any) -> list[str]:
        await self._lead(lead_id)
        return await self._repo.tags_for(f"lead:{lead_id}")

    async def add(self, lead_id: Any, tag: str) -> dict[str, Any]:
        """Idempotent. Returns ``{"tag", "created", "marketing"}``; ``marketing`` = a flow trigger was queued."""
        from app.platform import events as platform_events

        value = check_manual_tag(tag)
        row = await self._lead(lead_id)
        created = await self._repo.add_tag(
            subject_key=f"lead:{row['lead_id']}", tag=value, lead_id=str(row["lead_id"]),
            bitrix_lead_id=row.get("bitrix_lead_id"), bitrix_deal_id=row.get("bitrix_deal_id"),
            email=row.get("email"), phone=row.get("phone"), matrix_row=None,
        )
        queued = False
        if created and row.get("email"):
            payload = {
                "tag": value, "event": None, "flags": [], "lead_id": str(row["lead_id"]),
                "entity": "deal" if row.get("bitrix_deal_id") else "lead",
                "crm_id": row.get("bitrix_deal_id") or row.get("bitrix_lead_id"),
                "crm_lead_id": row.get("bitrix_lead_id"), "crm_deal_id": row.get("bitrix_deal_id"),
                "email": row.get("email"), "phone": row.get("phone"), "customer_name": row.get("full_name"),
                "company": row.get("company"), "owner": None, "deal_value": None, "currency": None,
                "loss_reason": None, "meeting_at": None, "lead": _jsonable(row), "manual": True,
            }
            key = f"milestone:lead:{row['lead_id']}:{value}:manual:{uuid.uuid4().hex[:12]}"
            queued = bool(await platform_events.publish_now(
                platform_events.IntegrationEvent(MILESTONE_EVENT, key, payload)))
        return {"lead_id": str(row["lead_id"]), "tag": value, "created": created, "marketing": queued}

    async def remove(self, lead_id: Any, tag: str) -> dict[str, Any]:
        value = check_manual_tag(tag)
        row = await self._lead(lead_id)
        removed = await self._repo.remove_tag(subject_key=f"lead:{row['lead_id']}", tag=value)
        if not removed:
            raise NotFoundError(f"The lead has no {value} tag")
        return {"lead_id": str(row["lead_id"]), "tag": value, "removed": True}


# =========================================================================== Sales Academy CRM records


def _plain(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def record_view(record: CrmRecord, url: str | None = None) -> dict[str, Any]:
    """A CRM record without the provider's raw payload."""
    data = asdict(record) if is_dataclass(record) else dict(record)
    data.pop("raw", None)
    data["ref"] = {"kind": record.ref.kind.value, "id": record.ref.id}
    if url:
        data["url"] = url
    return _plain(data)


async def stage_catalog() -> list[dict[str, Any]]:
    """The synced CRM stages as flow keys (``lead:<id>`` / ``deal:<id>``) for the flow builder."""
    from app.modules.sales.infrastructure.database import crm_session
    from app.modules.sales.infrastructure.repositories import CrmRepository

    async with crm_session() as session:
        rows = await CrmRepository(session).list_stage_map()
    return [
        {"key": f"{row['entity_type']}:{row['bitrix_stage_id']}", "name": row.get("name"),
         "entity": row["entity_type"], "pipeline": None if row["entity_type"] == "lead" else str(row.get("category_id") or 0),
         "semantic_key": row.get("semantic_key")}
        for row in rows
    ]


class SalesAcademyCrm:
    """Sales Academy-scoped reads and write-backs on the CRM (``CrmProvider``)."""

    def __init__(self, repo: Any, crm: CrmProvider, settings: Settings) -> None:
        self._repo = repo
        self._crm = crm
        self._settings = settings

    # ------------------------------------------------------------------ scope

    async def lead_in_scope(self, record: CrmRecord) -> bool:
        if record.originator == ORIGINATOR_ID:
            return True
        if str(record.source_description or "").startswith(SALES_ACADEMY_SOURCE):
            return True
        bitrix_id = int_id(record.ref.id)
        return bitrix_id is not None and await self._repo.get_lead_by_bitrix(bitrix_id) is not None

    async def deal_in_scope(self, record: CrmRecord) -> bool:
        category = self._settings.crm_deal_category_id
        if category is not None:
            return str(record.pipeline or "") == str(category)
        bitrix_id = int_id(record.ref.id)
        if bitrix_id is not None:
            if await self._repo.get_lead_by_deal(bitrix_id) is not None:
                return True
            if await self._repo.get_execution(f"crm-deal-{bitrix_id}") is not None:
                return True
        source_lead = int_id(record.lead_id)
        return source_lead is not None and await self._repo.get_lead_by_bitrix(source_lead) is not None

    async def _scoped(self, entity: str, entity_id: str | int) -> CrmRecord:
        if entity not in ("lead", "deal"):
            raise ValidationError("entity must be lead or deal")
        record = await self._crm.get(ref(entity, entity_id))
        if record is None:
            raise NotFoundError(f"{entity} {entity_id} not found in the CRM")
        allowed = await (self.lead_in_scope(record) if entity == "lead" else self.deal_in_scope(record))
        if not allowed:
            raise OutOfScopeError(f"{entity} {entity_id} is not a Sales Academy record")
        return record

    # ------------------------------------------------------------------ reads

    async def record(self, entity: str, entity_id: str | int) -> CrmRecord:
        """The Sales Academy record itself, for the other use cases of this module."""
        return await self._scoped(entity, entity_id)

    async def get(self, entity: str, entity_id: str | int) -> dict[str, Any]:
        record = await self._scoped(entity, entity_id)
        return record_view(record, self._crm.record_url(record.ref))

    async def contact(self, contact_id: str | int, *, deal_id: str | int) -> dict[str, Any]:
        """A contact, reachable only through the Sales Academy deal it is attached to."""
        deal = await self._scoped("deal", deal_id)
        if str(deal.contact_id or "") != str(contact_id):
            raise OutOfScopeError(f"contact {contact_id} is not the contact of deal {deal_id}")
        record = await self._crm.get(EntityRef(EntityKind.CONTACT, str(contact_id)))
        if record is None:
            raise NotFoundError(f"contact {contact_id} not found in the CRM")
        return record_view(record, self._crm.record_url(record.ref))

    async def deals_for_lead(self, bitrix_lead_id: str | int) -> list[dict[str, Any]]:
        await self._scoped("lead", bitrix_lead_id)
        deals = await self._crm.deals_for_lead(str(bitrix_lead_id))
        out = []
        for deal in deals:
            category = self._settings.crm_deal_category_id
            # Converted from a Sales Academy lead: in scope unless a different pipeline is pinned.
            if category is None or str(deal.pipeline or "") == str(category):
                out.append(record_view(deal, self._crm.record_url(deal.ref)))
        return out

    async def list_deals(self, *, statuses: list[str] | None = None, limit: int = 50) -> list[dict[str, Any]]:
        category = self._settings.crm_deal_category_id
        pipeline = None if category is None else str(category)
        records = await self._crm.list_deals(pipeline=pipeline, statuses=list(statuses or []),
                                             limit=min(max(limit, 1), 200) if category is not None else 200)
        out = []
        for record in records:
            if await self.deal_in_scope(record):
                out.append(record_view(record, self._crm.record_url(record.ref)))
            if len(out) >= limit:
                break
        return out

    async def user(self, user_id: str | int) -> dict[str, Any]:
        user = await self._crm.get_user(str(user_id))
        if user is None:
            raise NotFoundError(f"CRM user {user_id} not found")
        return _plain(asdict(user))

    async def pipelines(self) -> dict[str, Any]:
        items = [_plain(asdict(item)) for item in await self._crm.list_pipelines()]
        category = self._settings.crm_deal_category_id
        return {"pipelines": items, "sales_academy_pipeline": None if category is None else str(category)}

    async def stages(self, kind: str, pipeline: str | None = None) -> list[dict[str, Any]]:
        if kind not in ("lead", "deal"):
            raise ValidationError("kind must be lead or deal")
        if kind == "deal" and pipeline is None and self._settings.crm_deal_category_id is not None:
            pipeline = str(self._settings.crm_deal_category_id)
        return [_plain(asdict(stage)) for stage in await self._crm.list_stages(EntityKind(kind), pipeline)]

    async def record_url(self, entity: str, entity_id: str | int) -> dict[str, Any]:
        record = await self._scoped(entity, entity_id)
        return {"entity": entity, "id": str(entity_id), "url": self._crm.record_url(record.ref)}

    # ------------------------------------------------------------------ write-backs

    async def add_note(self, entity: str, entity_id: str | int, text: str) -> dict[str, Any]:
        body = (text or "").strip()
        if not body:
            raise ValidationError("The note is empty")
        record = await self._scoped(entity, entity_id)
        note_id = await self._crm.add_note(record.ref, body[:4000])
        return {"entity": entity, "id": str(entity_id), "note_id": note_id}

    async def add_task(self, entity: str, entity_id: str | int, *, title: str, description: str = "",
                       deadline_hours: int = 24, assignee_id: str | None = None) -> dict[str, Any]:
        if not (title or "").strip():
            raise ValidationError("The task needs a title")
        if not 1 <= deadline_hours <= 24 * 30:
            raise ValidationError("deadline_hours must be between 1 and 720")
        record = await self._scoped(entity, entity_id)
        assignee = str(assignee_id or record.assignee_id or self._settings.crm_manager_user_id or "")
        if not assignee:
            raise ValidationError("No rep to assign the task to; pass assignee_id")
        deadline = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=deadline_hours)
        task_id = await self._crm.add_task(TaskDraft(
            title=title.strip()[:250], description=(description or "").strip()[:4000], assignee_id=assignee,
            deadline=deadline, links=(record.ref,)))
        return {"entity": entity, "id": str(entity_id), "task_id": task_id, "assignee_id": assignee,
                "deadline": deadline.isoformat()}


    async def move(self, entity: str, entity_id: str | int, status_id: str) -> dict[str, Any]:
        """Move a Sales Academy lead to a status, or a deal to a stage of its own pipeline. The id must
        exist in the CRM (``stages``). The journey reacts like after a rep's move (outbound webhook)."""
        target = (status_id or "").strip()
        if not target:
            raise ValidationError("status_id is required")
        record = await self._scoped(entity, entity_id)
        pipeline = None if entity == "lead" else (str(record.pipeline) if record.pipeline not in (None, "") else "0")
        stages = await self._crm.list_stages(EntityKind(entity), pipeline)
        match = next((stage for stage in stages if stage.id == target), None)
        if match is None:
            names = ", ".join(f"{stage.id} ({stage.name})" for stage in stages[:40])
            raise ValidationError(f"{target} is not a {entity} stage here. Valid: {names}")
        before = record.status
        if before != target:
            await self._crm.update(record.ref, RecordChanges(status=target))
            if entity == "lead":
                # The board shows the new column at once; the journey's own sync follows.
                row = await self._repo.get_lead_by_bitrix(int(entity_id))
                if row is not None:
                    await self._repo.update_lead(row["lead_id"], bitrix_status_id=target)
        return {"entity": entity, "id": str(entity_id), "from": before, "to": target, "to_name": match.name,
                "changed": before != target}

    # ------------------------------------------------------------------ record edits (CrmAdmin)

    def _admin(self) -> CrmAdmin:
        if not isinstance(self._crm, CrmAdmin):
            raise CrmCapabilityUnavailable(f"the {getattr(self._crm, 'name', 'CRM')} provider cannot do this")
        return self._crm

    async def fields(self, entity: str) -> list[dict[str, Any]]:
        """Every field of a lead, deal or contact: code, neutral name, type, writable."""
        if entity not in ("lead", "deal", "contact"):
            raise ValidationError("entity must be lead, deal or contact")
        return await self._admin().field_schema(EntityKind(entity))

    async def update_fields(self, entity: str, entity_id: str | int, fields: dict[str, Any]) -> dict[str, Any]:
        """Edit a Sales Academy lead or deal (neutral names, custom fields, writable UF_CRM_ codes).
        A lead's local row follows at once (name, email, phone, company, rep), like a CRM edit."""
        if not fields:
            raise ValidationError("Nothing to change: pass at least one field")
        record = await self._scoped(entity, entity_id)
        try:
            changed = await self._admin().update_fields(record.ref, fields)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        synced: dict[str, Any] = {}
        if entity == "lead":
            synced = await self._sync_local_lead(entity_id)
        return {"entity": entity, "id": str(entity_id), "changed": changed, "local": sorted(synced)}

    async def update_contact(self, contact_id: str | int, fields: dict[str, Any], *, deal_id: str | int) -> dict[str, Any]:
        """Edit the contact of a Sales Academy deal (reachable only through that deal)."""
        deal = await self._scoped("deal", deal_id)
        if str(deal.contact_id or "") != str(contact_id):
            raise OutOfScopeError(f"contact {contact_id} is not the contact of deal {deal_id}")
        try:
            changed = await self._admin().update_fields(EntityRef(EntityKind.CONTACT, str(contact_id)), fields)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        return {"entity": "contact", "id": str(contact_id), "changed": changed}

    async def _sync_local_lead(self, bitrix_lead_id: str | int) -> dict[str, Any]:
        from app.modules.sales.application.lead_sync import sync_lead_row

        bitrix_id = int_id(bitrix_lead_id)
        row = await self._repo.get_lead_by_bitrix(bitrix_id) if bitrix_id is not None else None
        if row is None:
            return {}
        return await sync_lead_row(self._repo, row, await self._crm.get(ref("lead", bitrix_lead_id)))

    async def _pipeline_stage(self, pipeline: str, stage_id: str) -> Any:
        stages = await self._crm.list_stages(EntityKind.DEAL, str(pipeline))
        match = next((stage for stage in stages if stage.id == stage_id), None)
        if match is None:
            names = ", ".join(f"{stage.id} ({stage.name})" for stage in stages[:40])
            raise ValidationError(f"{stage_id} is not a stage of pipeline {pipeline}. Valid: {names}")
        return match

    async def _check_pipeline(self, pipeline: str) -> None:
        if not any(item.id == str(pipeline) for item in await self._crm.list_pipelines()):
            raise ValidationError(f"pipeline {pipeline} does not exist (see crm.pipelines)")

    async def convert_lead(self, bitrix_lead_id: str | int, *, pipeline: str, stage_id: str | None = None,
                           title: str | None = None, amount: Any = None, currency: str | None = None) -> dict[str, Any]:
        """Lead -> contact + deal in ``pipeline`` / ``stage_id`` (its first stage by default); the lead
        goes to CONVERTED. Idempotent: a lead that already has a deal returns that deal."""
        record = await self._scoped("lead", bitrix_lead_id)
        existing = await self._crm.deals_for_lead(str(bitrix_lead_id))
        if existing:
            deal = existing[0]
            return {"lead_id": str(bitrix_lead_id), "deal_id": deal.ref.id, "pipeline": deal.pipeline,
                    "stage_id": deal.status, "created": False, "url": self._crm.record_url(deal.ref)}
        await self._check_pipeline(pipeline)
        if stage_id is None:
            stages = [s for s in await self._crm.list_stages(EntityKind.DEAL, str(pipeline)) if s.group == StageGroup.OPEN]
            if not stages:
                raise ValidationError(f"pipeline {pipeline} has no open stage")
            stage_id = stages[0].id
        else:
            await self._pipeline_stage(pipeline, stage_id)
        admin = self._admin()
        contact_id = record.contact_id
        if not contact_id:
            contact: dict[str, Any] = {"first_name": record.first_name or record.title or "—"}
            if record.last_name:
                contact["last_name"] = record.last_name
            if record.emails:
                contact["emails"] = list(record.emails)
            if record.phones:
                contact["phones"] = list(record.phones)
            if record.position:
                contact["position"] = record.position
            if record.assignee_id:
                contact["assignee_id"] = record.assignee_id
            contact_id = await admin.create_contact(contact)
        deal_fields: dict[str, Any] = {
            "title": (title or record.company or record.title or f"Lead {bitrix_lead_id}")[:250],
            "contact_id": contact_id, "pipeline": str(pipeline), "stage_id": stage_id, "lead_id": str(bitrix_lead_id),
            "source_description": record.source_description or SALES_ACADEMY_SOURCE,
        }
        if record.assignee_id:
            deal_fields["assignee_id"] = record.assignee_id
        if amount not in (None, ""):
            deal_fields["amount"] = amount
        if currency:
            deal_fields["currency"] = currency
        deal_id = await admin.create_deal(deal_fields)
        await self._crm.update(record.ref, RecordChanges(status=CONVERTED_STATUS))
        row = await self._repo.get_lead_by_bitrix(int(bitrix_lead_id))
        if row is not None:
            await self._repo.update_lead(row["lead_id"], bitrix_deal_id=int(deal_id), bitrix_status_id=CONVERTED_STATUS)
        return {"lead_id": str(bitrix_lead_id), "deal_id": str(deal_id), "contact_id": str(contact_id),
                "pipeline": str(pipeline), "stage_id": stage_id, "created": True,
                "url": self._crm.record_url(ref("deal", deal_id))}

    async def move_deal_pipeline(self, deal_id: str | int, *, pipeline: str, stage_id: str | None = None) -> dict[str, Any]:
        """Move a Sales Academy deal to another pipeline (its first open stage unless ``stage_id``)."""
        record = await self._scoped("deal", deal_id)
        await self._check_pipeline(pipeline)
        if stage_id is None:
            stages = [s for s in await self._crm.list_stages(EntityKind.DEAL, str(pipeline)) if s.group == StageGroup.OPEN]
            if not stages:
                raise ValidationError(f"pipeline {pipeline} has no open stage")
            stage_id = stages[0].id
        else:
            await self._pipeline_stage(pipeline, stage_id)
        before = (record.pipeline or "0", record.status)
        if before == (str(pipeline), stage_id):
            return {"deal_id": str(deal_id), "pipeline": str(pipeline), "stage_id": stage_id, "changed": False}
        await self._admin().move_deal_pipeline(str(deal_id), str(pipeline), stage_id)
        category = self._settings.crm_deal_category_id
        return {"deal_id": str(deal_id), "from": {"pipeline": before[0], "stage_id": before[1]},
                "pipeline": str(pipeline), "stage_id": stage_id, "changed": True,
                "leaves_sales_academy_scope": category is not None and str(category) != str(pipeline)}

    # ------------------------------------------------------------------ stages and pipelines (CrmAdmin)

    async def _resync_stages(self) -> None:
        from app.modules.sales.application.services import sync_stage_map

        await sync_stage_map(self._repo, self._crm, sales_category_id=self._settings.crm_deal_category_id or 0)

    @staticmethod
    def _kind(kind: str) -> EntityKind:
        if kind not in ("lead", "deal"):
            raise ValidationError("kind must be lead or deal")
        return EntityKind(kind)

    async def create_stage(self, kind: str, *, name: str, pipeline: str | None = None, sort: int | None = None,
                           color: str | None = None, group: str = "open") -> dict[str, Any]:
        name = (name or "").strip()
        if not name or len(name) > 100:
            raise ValidationError("The stage needs a name (at most 100 characters)")
        if color and not COLOR.match(color):
            raise ValidationError("color is #RRGGBB")
        try:
            stage_group = StageGroup(group)
        except ValueError as exc:
            raise ValidationError("group is open or lost (won stages are fixed by the CRM)") from exc
        if stage_group == StageGroup.WON:
            raise ValidationError("group is open or lost (won stages are fixed by the CRM)")
        entity = self._kind(kind)
        if entity == EntityKind.DEAL:
            pipeline = str(pipeline if pipeline is not None else (self._settings.crm_deal_category_id or 0))
            await self._check_pipeline(pipeline)
        try:
            stage = await self._admin().create_stage(entity, name=name, pipeline=pipeline, sort=sort, color=color,
                                                     group=stage_group)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        await self._resync_stages()
        return {"created": _plain(asdict(stage))}

    async def update_stage(self, kind: str, stage_id: str, *, pipeline: str | None = None, name: str | None = None,
                           sort: int | None = None, color: str | None = None) -> dict[str, Any]:
        if name is not None and not 0 < len(name.strip()) <= 100:
            raise ValidationError("name must be 1–100 characters")
        if color and not COLOR.match(color):
            raise ValidationError("color is #RRGGBB")
        if name is None and sort is None and not color:
            raise ValidationError("Nothing to change: pass name, sort or color")
        entity = self._kind(kind)
        if entity == EntityKind.DEAL and pipeline is None:
            pipeline = str(self._settings.crm_deal_category_id or 0)
        try:
            stage = await self._admin().update_stage(entity, stage_id, pipeline=pipeline,
                                                     name=name.strip() if name else None, sort=sort, color=color)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        await self._resync_stages()
        return {"updated": _plain(asdict(stage))}

    async def delete_stage(self, kind: str, stage_id: str, *, pipeline: str | None = None) -> dict[str, Any]:
        """Only an empty, non-system stage that no automation is set up to use."""
        entity = self._kind(kind)
        if entity == EntityKind.DEAL and pipeline is None:
            pipeline = str(self._settings.crm_deal_category_id or 0)
        bare = stage_id.split(":")[-1]
        if bare in SYSTEM_STAGES:
            raise ValidationError(f"{stage_id} is a system stage of the CRM and cannot be deleted")
        if entity == EntityKind.LEAD:
            from app.modules.sales.domain.no_answer import parse_rungs

            ladder = {status for rung in parse_rungs(self._settings.crm_lead_no_answer_status_ids) for status in rung}
            if stage_id in ladder:
                raise ValidationError(f"{stage_id} is a rung of the No Answer ladder (CRM_LEAD_NO_ANSWER_STATUS_IDS)")
        admin = self._admin()
        if await admin.stage_has_records(entity, stage_id, pipeline=pipeline):
            raise ValidationError(f"{stage_id} still holds {entity.value}s: move them out first")
        try:
            await admin.delete_stage(entity, stage_id, pipeline=pipeline)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        await self._resync_stages()
        return {"deleted": stage_id, "kind": kind, "pipeline": pipeline}

    async def create_pipeline(self, name: str, *, sort: int | None = None) -> dict[str, Any]:
        name = (name or "").strip()
        if not name or len(name) > 100:
            raise ValidationError("The pipeline needs a name (at most 100 characters)")
        try:
            pipeline = await self._admin().create_pipeline(name, sort=sort)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        await self._resync_stages()
        stages = await self._crm.list_stages(EntityKind.DEAL, pipeline.id)
        return {"created": _plain(asdict(pipeline)), "stages": [_plain(asdict(stage)) for stage in stages]}

    async def rename_pipeline(self, pipeline_id: str, name: str) -> dict[str, Any]:
        name = (name or "").strip()
        if not name or len(name) > 100:
            raise ValidationError("The pipeline needs a name (at most 100 characters)")
        try:
            pipeline = await self._admin().rename_pipeline(str(pipeline_id), name)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        return {"updated": _plain(asdict(pipeline))}

    async def permissions(self) -> dict[str, Any]:
        """Bitrix scopes each endpoint holds vs. what the backend needs, and which outbound events
        arrived in the last 7 days (the outbound webhook's checklist)."""
        granted = await self._admin().granted_scopes() if isinstance(self._crm, CrmAdmin) else None
        endpoints: dict[str, Any] = {}
        for name, value in (granted or {}).items():
            if isinstance(value, str):
                endpoints[name] = {"error": value, "missing": sorted(REQUIRED_SCOPES)}
            else:
                have = set(value)
                missing = sorted(scope for scope, alternatives in REQUIRED_SCOPES.items() if not have & alternatives)
                endpoints[name] = {"scopes": sorted(have), "missing": missing}
        received = await self._repo.inbound_event_counts(days=7) if hasattr(self._repo, "inbound_event_counts") else {}
        events = [{"event": name, "purpose": purpose, "received_7d": int(received.get(name, 0))}
                  for name, purpose in OUTBOUND_EVENTS.items()]
        return {
            "inbound_webhook": {"required": {k: sorted(v) for k, v in REQUIRED_SCOPES.items()},
                                "endpoints": endpoints,
                                "admin_needed_for": "creating, editing and deleting stages and pipelines"},
            "outbound_webhook": {"events": events,
                                 "note": "Bitrix sends no event for stage or pipeline edits; stage tools re-sync at once"},
            "probe": await self._crm.probe(),
        }

    async def mark_no_answer(self, bitrix_lead_id: str | int) -> dict[str, Any]:
        """The rep's call was not answered: move the lead to No Answer 1 (the journey runs the ladder)."""
        from app.modules.sales.domain.no_answer import rules_from

        rules = rules_from(self._settings)
        if not rules.enabled or not rules.statuses:
            raise ValidationError("The no-answer ladder is off (CRM_NO_ANSWER_ENABLED)")
        record = await self._scoped("lead", bitrix_lead_id)
        level = rules.level(record.status)
        if level:
            return {"entity": "lead", "id": str(bitrix_lead_id), "from": record.status, "to": record.status,
                    "changed": False, "detail": f"already in No Answer {level}"}
        return await self.move("lead", bitrix_lead_id, rules.statuses[0])


__all__ = [
    "LeadTagService",
    "OutOfScopeError",
    "RESERVED_TAG_AREAS",
    "RESERVED_TAG_PREFIXES",
    "SalesAcademyCrm",
    "stage_catalog",
    "check_manual_tag",
    "record_view",
]
