"""Keep ``crm.leads`` in step with the CRM: what a rep edits in Bitrix is what the backend holds.

Called for every CRM change of a Sales Academy lead (outbound webhook, reconciler) and on every
journey refresh:

- **edited**: name, email, phone, company, rep and stage are copied onto the lead row. A changed
  email, name or company is passed to marketing (``sales.contact_snapshot``) so the contact and
  ActiveCampaign follow; messages always read the CRM record itself, so a new phone number is
  used from the next WhatsApp on.
- **deleted**: the row is marked ``deleted`` (stage junk). The journey, its sequences and the
  nurture series stop at their next check; a deleted lead is never restarted.
"""

from __future__ import annotations

import hashlib
import logging
from typing import Any

from app.modules.integrations.domain.models import CrmRecord
from app.modules.sales.application.crm import int_id
from app.modules.sales.domain.models import LeadStage, resolve_lead_stage

logger = logging.getLogger("app.crm.lead_sync")

# crm.leads column -> max length (20270204_crm_foundation.sql)
_LIMITS = {"full_name": 150, "email": 254, "phone": 32, "company": 200}
SNAPSHOT_FIELDS = frozenset({"email", "full_name", "company"})
DELETED = "deleted"


def contact_changes(row: dict[str, Any], record: CrmRecord) -> dict[str, Any]:
    """Contact fields that differ between the lead row and the CRM record (empty CRM values never
    wipe what we have: a rep clearing a field by mistake must not lose the customer's email)."""
    wanted = {
        "full_name": record.full_name or None,
        "email": record.email,
        "phone": record.phone,
        "company": record.company or record.title,
    }
    changes: dict[str, Any] = {}
    for key, value in wanted.items():
        text = str(value or "").strip()[: _LIMITS[key]]
        if text and text != str(row.get(key) or "").strip():
            changes[key] = text
    return changes


async def sync_lead_row(repo: Any, row: dict[str, Any], record: CrmRecord | None) -> dict[str, Any]:
    """Copy the CRM record onto ``row``. Returns the changed columns (``{"status": "deleted"}`` for a
    deleted record). Publishing to marketing never fails the sync."""
    lead_id = str(row["lead_id"])
    if record is None:
        if row.get("status") == DELETED:
            return {}
        await repo.update_lead(lead_id, status=DELETED, stage=LeadStage.JUNK.value)
        logger.info("crm_lead_deleted_in_crm", extra={"lead_id": lead_id, "bitrix_lead_id": row.get("bitrix_lead_id")})
        return {"status": DELETED}
    changes = contact_changes(row, record)
    if record.status and record.status != row.get("bitrix_status_id"):
        changes["bitrix_status_id"] = str(record.status)[:50]
    stage = resolve_lead_stage(record.status, await repo.stage_map("lead"), record.stage_group)
    if stage is not None and stage.value != row.get("stage"):
        changes["stage"] = stage.value
    assignee = int_id(record.assignee_id)
    if assignee and assignee != row.get("assigned_user_id"):
        changes["assigned_user_id"] = assignee
    if not changes:
        return {}
    await repo.update_lead(lead_id, **changes)
    if SNAPSHOT_FIELDS & changes.keys():
        await _publish_snapshot(row, changes)
        logger.info("crm_lead_contact_synced", extra={"lead_id": lead_id, "fields": sorted(changes)})
    if "bitrix_status_id" in changes and row.get("bitrix_lead_id"):
        await publish_stage_changed({**row, **changes}, entity="lead", bitrix_id=int(row["bitrix_lead_id"]),
                                    status=changes["bitrix_status_id"], previous=row.get("bitrix_status_id"))
    return changes


STAGE_CHANGED_EVENT = "sales.stage_changed"


async def publish_stage_changed(row: dict[str, Any] | None, *, entity: str, bitrix_id: int, status: str,
                                previous: str | None) -> None:
    """A Sales Academy lead or deal entered a CRM stage: marketing starts the custom flows whose
    trigger is that stage (``lead:<id>`` / ``deal:<id>``). Best effort, never fails the sync.
    The key holds the move and the hour, so a repeated webhook queues nothing new while a later
    return to the same stage still counts."""
    from datetime import UTC, datetime

    from app.platform import events as platform_events

    email = str((row or {}).get("email") or "").strip()
    if not email or not status or status == previous:
        return
    hour = datetime.now(UTC).strftime("%Y%m%d%H")
    try:
        await platform_events.publish_now(platform_events.IntegrationEvent(
            STAGE_CHANGED_EVENT,
            f"stage:{entity}:{bitrix_id}:{previous or '-'}>{status}:{hour}",
            {
                "email": email,
                "lead_id": str(row["lead_id"]) if row and row.get("lead_id") else None,
                "entity": entity,
                "stage": f"{entity}:{status}",
                "previous": f"{entity}:{previous}" if previous else None,
                "crm_lead_id": (row or {}).get("bitrix_lead_id") if entity == "deal" else bitrix_id,
                "crm_deal_id": bitrix_id if entity == "deal" else (row or {}).get("bitrix_deal_id"),
                "full_name": (row or {}).get("full_name"),
                "company": (row or {}).get("company"),
            },
        ))
    except Exception:  # noqa: BLE001 - flows are extra; the sync itself is done
        logger.warning("crm_stage_changed_publish_failed", extra={"entity": entity, "id": bitrix_id})


async def sync_contact(repo: Any, crm: Any, contact_id: str | int) -> dict[str, Any]:
    """A contact edited in the CRM (``ONCRMCONTACTUPDATE``): copy its name, email and phone onto
    the Sales Academy lead it was converted from. Contacts with no lead of ours are ignored."""
    from app.modules.integrations.domain.models import EntityKind, EntityRef

    record = await crm.get(EntityRef(EntityKind.CONTACT, str(contact_id)))
    source_lead = int_id(record.lead_id) if record else None
    row = await repo.get_lead_by_bitrix(source_lead) if source_lead is not None else None
    if record is None or row is None or row.get("status") == DELETED:
        return {}
    changes = {key: value for key, value in contact_changes(row, record).items() if key != "company"}
    if not changes:
        return {}
    await repo.update_lead(str(row["lead_id"]), **changes)
    if SNAPSHOT_FIELDS & changes.keys():
        await _publish_snapshot(row, changes)
    logger.info("crm_contact_synced", extra={"lead_id": str(row["lead_id"]), "fields": sorted(changes)})
    return changes


async def _publish_snapshot(row: dict[str, Any], changes: dict[str, Any]) -> None:
    from app.platform import events as platform_events

    merged = {**row, **changes}
    email = str(merged.get("email") or "").strip()
    if not email:
        return
    # Same details -> same key: a repeated webhook queues nothing new (outbox keys are unique).
    digest = hashlib.sha1(
        f"{email.lower()}|{merged.get('full_name') or ''}|{merged.get('company') or ''}".encode()
    ).hexdigest()[:20]
    try:
        await platform_events.publish_now(platform_events.IntegrationEvent(
            "sales.contact_snapshot",
            f"crm-edit:{row['lead_id']}:{digest}",
            {
                "email": email,
                "lead_id": str(row["lead_id"]),
                "full_name": merged.get("full_name"),
                "company": merged.get("company"),
                "crm_lead_id": merged.get("bitrix_lead_id"),
                "crm_deal_id": merged.get("bitrix_deal_id"),
                "unsubscribed": False,
            },
        ))
    except Exception:  # noqa: BLE001 - marketing mirror; the row itself is already updated
        logger.warning("crm_lead_snapshot_failed", extra={"lead_id": str(row["lead_id"])})
