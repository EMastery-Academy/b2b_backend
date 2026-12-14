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
from app.modules.integrations.application.ports import CrmProvider
from app.modules.integrations.domain.conventions import ORIGINATOR_ID
from app.modules.integrations.domain.models import (
    CrmRecord,
    EntityKind,
    EntityRef,
    RecordChanges,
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
    "check_manual_tag",
    "record_view",
]
