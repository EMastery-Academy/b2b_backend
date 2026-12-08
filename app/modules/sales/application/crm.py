"""Sales-side helpers over the neutral CRM port.

The journeys keep CRM ids as integers in their tables and workflow inputs (``bitrix_lead_id``,
``bitrix_deal_id``: names kept for the B2C cutover); these helpers turn them into
``EntityRef``s and read custom fields from ``CrmRecord.custom``.
"""

from __future__ import annotations

from typing import Any

from app.core.config import Settings
from app.modules.integrations.application.ports import CrmProvider
from app.modules.integrations.domain.models import CrmRecord, CustomField, EntityKind, EntityRef
from app.modules.sales.domain.models import LeadFieldCodes


def ref(entity: str, entity_id: int | str) -> EntityRef:
    return EntityRef(EntityKind(entity), str(entity_id))


def lead_ref(entity_id: int | str) -> EntityRef:
    return EntityRef(EntityKind.LEAD, str(entity_id))


def deal_ref(entity_id: int | str) -> EntityRef:
    return EntityRef(EntityKind.DEAL, str(entity_id))


def int_id(value: Any) -> int | None:
    text = str(value or "").strip()
    return int(text) if text.isdigit() and int(text) > 0 else None


def custom_value(record: CrmRecord | None, key: CustomField) -> Any:
    return None if record is None else record.custom.get(key.value)


def custom_text(record: CrmRecord | None, key: CustomField) -> str | None:
    """A custom field as text: first non-empty item of a multiple field, ``VALUE`` of an object."""
    value = custom_value(record, key)
    if isinstance(value, (list, tuple)):
        value = next((item for item in value if item), None)
    if isinstance(value, dict):
        value = value.get("VALUE") or value.get("value")
    text = str(value).strip() if value not in (None, "", False) else ""
    return text or None


def custom_list(record: CrmRecord | None, key: CustomField) -> list[str]:
    value = custom_value(record, key)
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if item not in (None, "")]
    return [item for item in str(value or "").split(",") if item]


def is_truthy(value: Any) -> bool:
    if isinstance(value, (list, tuple)):
        value = next((v for v in value if v not in (None, "")), None)
    if isinstance(value, bool):
        return value
    return str(value or "").strip().upper() in {"Y", "1", "TRUE", "YES"}


def record_link(crm: CrmProvider, target: EntityRef) -> str:
    return crm.record_url(target) or f"{target.kind.value} #{target.id}"


def lead_field_codes(settings: Settings) -> LeadFieldCodes:
    import json
    import logging

    try:
        raw = json.loads(getattr(settings, "crm_lead_segment_fields", "") or "{}")
    except ValueError:
        logging.getLogger("app.crm").warning("crm_lead_segment_fields_invalid_json")
        raw = {}
    segment = {str(k): str(v).strip() for k, v in raw.items() if str(v or "").strip()} if isinstance(raw, dict) else {}
    return LeadFieldCodes(
        employees_band=getattr(settings, "crm_lead_band_field", None),
        employees_band_enum=getattr(settings, "crm_lead_band_enum_field", None),
        country_enum=getattr(settings, "crm_lead_country_enum_field", None),
        segment=segment,
    )
