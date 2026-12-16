"""Sales tests fake the CRM in the Bitrix REST dialect (the shape the B2C tests used) and run it
through the real ``BitrixCrmProvider``, so the neutral translation is exercised too."""

from __future__ import annotations

from typing import Any

from app.core.config import get_settings
from app.modules.integrations.domain.models import CrmRecord, EntityKind, EntityRef
from app.modules.integrations.infrastructure.bitrix.provider import (
    DEAL_FIELD_SETTINGS,
    BitrixCrmProvider,
    field_map_from_settings,
    known_users_from_settings,
)


def bitrix(dialect: Any, settings: Any = None) -> BitrixCrmProvider:
    """Wrap a raw Bitrix fake; field codes / users / domain from ``settings`` (default: test settings)."""
    base = get_settings()
    settings = settings if settings is not None else base
    fields = field_map_from_settings(base)
    fields.update(field_map_from_settings(settings))
    return BitrixCrmProvider(
        dialect,
        field_map=fields,
        deal_field_map=field_map_from_settings(settings, DEAL_FIELD_SETTINGS),
        outbound_token=getattr(settings, "bitrix24_outbound_token", None),
        domain=getattr(settings, "bitrix24_domain", None) or base.bitrix24_domain,
        known_users=known_users_from_settings(settings),
    )


def record(kind: str, raw: dict[str, Any], settings: Any = None) -> CrmRecord:
    """A raw Bitrix record as the provider would return it."""
    return bitrix(None, settings)._record(EntityKind(kind), {"ID": raw.get("ID", "0"), **raw})


def lead(entity_id: int | str) -> EntityRef:
    return EntityRef(EntityKind.LEAD, str(entity_id))


def lead_fields(booking: Any, *, origin_id: str, assigned_user_id: int | None, segment: Any = None,
                segment_fields: dict[str, str] | None = None) -> dict[str, Any]:
    """``crm.lead.add`` fields for a booking: the neutral draft rendered in the Bitrix dialect."""
    from dataclasses import replace

    from app.modules.sales.application.crm import lead_field_codes
    from app.modules.sales.domain.models import build_lead_draft

    codes = replace(lead_field_codes(get_settings()), segment=dict(segment_fields or {}))
    draft = build_lead_draft(booking, origin_id=origin_id, assigned_user_id=assigned_user_id, segment=segment, codes=codes)
    return bitrix(None)._lead_fields(draft)


crm_record = record


def user(name: str = "", email: str | None = None, user_id: str = "14") -> Any:
    from app.modules.integrations.domain.models import CrmUser

    return CrmUser(id=user_id, name=name, email=email)
