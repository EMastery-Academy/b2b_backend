"""CRM domain: semantic sales stages, the booking lead and its Bitrix24 field mapping.

Bitrix status/stage ids are portal configuration (``NEW``, ``IN_PROCESS``, ``C3:PREPARATION``…).
The workflow never compares raw ids: every id is resolved to a semantic stage through
``crm.stage_map`` (synced from ``crm.status.list``) with ``DEFAULT_*_STAGES`` as fallback.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from app.modules.integrations.domain.models import LeadDraft
from app.modules.integrations.domain.conventions import (  # noqa: F401 - re-exported
    _COMPOUND_HEADS,
    BACKEND_TAG,
    ORIGINATOR_ID,
    first_value,
    same_phone,
    split_full_name,
)


class LeadStage(StrEnum):
    NEW = "new"
    CONTACT_ATTEMPT = "contact_attempt"
    NO_ANSWER = "no_answer"  # No Answer 1/2/3: the customer did not pick up (domain/no_answer.py)
    CONTACTED = "contacted"
    MEETING = "meeting"  # a discovery meeting is booked on the lead (before conversion)
    MEETING_RESCHEDULE = "meeting_reschedule"  # Meeting Postponed / Missed: no reminders
    ATTENDED = "attended"  # "Meeting Done": the rep marked the discovery meeting as held
    NURTURE = "nurture"  # Retarget / Not a Lead: hand over to the SendPulse newsletter list
    QUALIFIED = "qualified"
    CONVERTED = "converted"
    JUNK = "junk"


class DealStage(StrEnum):
    NEW = "new"
    MEETING = "meeting"
    MEETING_HELD = "meeting_held"  # "تم الاجتماع": summary + thanks, then objection handling
    PROPOSAL = "proposal"
    HESITANT = "hesitant"  # "متردد / نيرتشر": hesitation funnel
    NEGOTIATION = "negotiation"
    WON = "won"
    LOST = "lost"


LEAD_TERMINAL = frozenset({LeadStage.CONVERTED, LeadStage.JUNK, LeadStage.NURTURE})
DEAL_TERMINAL = frozenset({DealStage.WON, DealStage.LOST})

# Bitrix24 out-of-the-box lead statuses. Portals usually add their own; those come from stage_map.
DEFAULT_LEAD_STAGES: dict[str, LeadStage] = {
    "NEW": LeadStage.NEW,
    "IN_PROCESS": LeadStage.CONTACT_ATTEMPT,
    "PROCESSED": LeadStage.QUALIFIED,
    "CONVERTED": LeadStage.CONVERTED,
    "JUNK": LeadStage.JUNK,
}
# Default deal pipeline (category 0); other categories prefix ids with ``C{n}:``.
DEFAULT_DEAL_STAGES: dict[str, DealStage] = {
    "NEW": DealStage.NEW,
    "PREPARATION": DealStage.MEETING,
    "PREPAYMENT_INVOICE": DealStage.PROPOSAL,
    "EXECUTING": DealStage.NEGOTIATION,
    "FINAL_INVOICE": DealStage.NEGOTIATION,
    "WON": DealStage.WON,
    "LOSE": DealStage.LOST,
}


def _semantics(value: Any) -> str | None:
    """Provider stage group (``won``/``lost``, a StageGroup) or stored semantics (``S``/``F``)."""
    text = str(value or "")
    return {"won": "S", "lost": "F", "S": "S", "F": "F"}.get(text)


def resolve_lead_stage(
    status_id: str | None, mapping: dict[str, str], semantics: Any = None
) -> LeadStage | None:
    semantics = _semantics(semantics)
    if not status_id:
        return None
    if status_id in mapping:
        # A synced stage with no key is deliberately "no automation" (never fall back to defaults).
        return LeadStage(mapping[status_id]) if mapping[status_id] else None
    if status_id in DEFAULT_LEAD_STAGES:
        return DEFAULT_LEAD_STAGES[status_id]
    if semantics == "S":
        return LeadStage.CONVERTED
    if semantics == "F":
        return LeadStage.JUNK
    return None


def resolve_deal_stage(
    stage_id: str | None, mapping: dict[str, str], semantics: Any = None
) -> DealStage | None:
    semantics = _semantics(semantics)
    if not stage_id:
        return None
    if stage_id in mapping:
        return DealStage(mapping[stage_id]) if mapping[stage_id] else None
    bare = stage_id.split(":", 1)[1] if ":" in stage_id else stage_id
    if bare in DEFAULT_DEAL_STAGES:
        return DEFAULT_DEAL_STAGES[bare]
    if semantics == "S":
        return DealStage.WON
    if semantics == "F":
        return DealStage.LOST
    return None


def guess_semantic_key(entity_type: str, stage_id: str, name: str, semantics: str | None) -> str | None:
    """Best-effort guess for a freshly synced stage; an admin confirms or fixes it."""
    if entity_type == "lead":
        stage = resolve_lead_stage(stage_id, {}, semantics)
        if stage is not None:
            return stage.value
        hints = {
            LeadStage.NO_ANSWER: ("no answer", "لم يرد", "لا يرد"),
            LeadStage.NURTURE: ("retarget", "not a lead", "نيرتشر", "nurtur", "متردد"),
            LeadStage.ATTENDED: ("meeting done", "attended", "حضر", "تم الاجتماع"),
            LeadStage.MEETING_RESCHEDULE: ("postpon", "missed", "مؤجل", "فائت"),
            LeadStage.MEETING: ("meeting sch", "scheduled", "موعد"),
            LeadStage.CONTACTED: ("contacted", "تم التواصل", "call me"),
            LeadStage.CONTACT_ATTEMPT: ("attempt", "محاولة"),
            LeadStage.QUALIFIED: ("qualif", "مؤهل"),
        }
    else:
        stage = resolve_deal_stage(stage_id, {}, semantics)
        if stage is not None:
            return stage.value
        hints = {
            DealStage.MEETING_HELD: ("تم الاجتماع", "meeting held", "held"),
            DealStage.HESITANT: ("متردد", "نيرتشر", "hesitant", "nurture"),
            DealStage.MEETING: ("meeting", "اجتماع", "موعد"),
            DealStage.PROPOSAL: ("proposal", "عرض"),
            DealStage.NEGOTIATION: ("negotiat", "تفاوض"),
        }
    lowered = (name or "").lower()
    for key, words in hints.items():
        if any(word in lowered for word in words):
            return key.value
    return None


# --------------------------------------------------------------------------- intake


@dataclass(frozen=True)
class EmployeeRange:
    value: str
    label: str
    enum_id: str | None
    maximum: int | None


# Mirrors EMPLOYEE_RANGES in b2b_sales_academy/demo1/src/lib/booking.ts.
EMPLOYEE_RANGES: tuple[EmployeeRange, ...] = (
    EmployeeRange("1-10", "1 – 10", None, 10),
    EmployeeRange("11-30", "11 – 30", "294", 30),
    EmployeeRange("31-50", "31 – 50", "296", 50),
    EmployeeRange("51-100", "51 – 100", "298", 100),
    EmployeeRange("101-500", "101 – 500", "304", 500),
    EmployeeRange("500+", "أكثر من 500", "1239", None),
)
EMPLOYEE_RANGE_BY_VALUE = {item.value: item for item in EMPLOYEE_RANGES}
# Bitrix lead enum ids for the countries the CRM filters on.
CRM_COUNTRY_ENUM = {"SA": "322", "BH": "324", "QA": "326"}
LEAD_SOURCE_LABELS = {
    "booking_form": "B2B Sales Academy — booking form",
    "direct_form": "B2B Sales Academy — direct landing",
    "fallback": "B2B Sales Academy — booking form (fallback)",
    "bitrix": "Bitrix24",
}


@dataclass(frozen=True)
class Attribution:
    utm_source: str | None = None
    utm_medium: str | None = None
    utm_campaign: str | None = None
    utm_content: str | None = None
    utm_term: str | None = None
    gclid: str | None = None
    fbclid: str | None = None
    referrer: str | None = None
    landing_path: str | None = None


@dataclass(frozen=True)
class BookingLead:
    company: str
    full_name: str
    phone: str
    email: str
    employees_band: str
    sales_employees: int
    country_code: str
    country_name: str
    website: str | None = None
    source: str = "booking_form"
    attribution: Attribution = field(default_factory=Attribution)






@dataclass(frozen=True)
class LeadFieldCodes:
    """CRM field codes for the booking form extras (portal configuration, from settings)."""

    employees_band: str | None = None  # text: the band label
    employees_band_enum: str | None = None  # list field: EmployeeRange.enum_id
    country_enum: str | None = None  # list field: CRM_COUNTRY_ENUM
    segment: dict[str, str] = field(default_factory=dict)  # CRM_LEAD_SEGMENT_FIELDS: key -> code


def build_lead_draft(
    lead: BookingLead,
    *,
    origin_id: str,
    assigned_user_id: int | None,
    segment: Any = None,
    codes: LeadFieldCodes | None = None,
    assessment: dict[str, Any] | None = None,
) -> LeadDraft:
    """The CRM lead for a booking; same mapping as demo1's ``buildLeadFields`` plus origin + UTM.

    ``segment`` (domain/segmentation.LeadSegment) adds the job title, the segmentation brief to
    the comments and, through ``codes.segment``, plain values to custom lead fields the portal
    admin created."""
    codes = codes or LeadFieldCodes()
    first, last = split_full_name(lead.full_name)
    band = EMPLOYEE_RANGE_BY_VALUE.get(lead.employees_band)
    comments = f"عدد موظفي المبيعات في الشركة: {lead.sales_employees}\n({BACKEND_TAG})"
    position = None
    extra: dict[str, Any] = {}
    if codes.employees_band:
        extra[codes.employees_band] = band.label if band else ""
    if codes.employees_band_enum and band and band.enum_id:
        extra[codes.employees_band_enum] = band.enum_id
    if codes.country_enum and lead.country_code in CRM_COUNTRY_ENUM:
        extra[codes.country_enum] = CRM_COUNTRY_ENUM[lead.country_code]
    if segment is not None:
        if segment.role:
            position = dict(segment.brief()).get("المسمى", "") or None
        comments = f"عدد موظفي المبيعات في الشركة: {lead.sales_employees}\n\n{segment.brief_text()}\n({BACKEND_TAG})"
        values = segment.bitrix_values()
        for key, code in codes.segment.items():
            if code and values.get(key):
                extra[code] = values[key][:1000]
    if assessment:  # they booked from an assessment result (LeadIntakeIn.assessment_token)
        comments = (f"نتيجة التقييم «{assessment.get('title')}»: {assessment.get('score')} من 100 — {assessment.get('level')}\n"
                    f"{assessment.get('url')}\n\n{comments}")
    attribution = lead.attribution
    utm = {
        key: value[:200]
        for key in ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term")
        if (value := getattr(attribution, key))
    }
    return LeadDraft(
        title=lead.company,
        first_name=first,
        last_name=last or "",
        company=lead.company,
        position=position,
        emails=(lead.email,),
        phones=(lead.phone,),
        website=lead.website or None,
        country_code=lead.country_code,
        country_name=lead.country_name,
        comments=comments,
        assignee_id=str(assigned_user_id) if assigned_user_id else None,
        source_description=LEAD_SOURCE_LABELS.get(lead.source, LEAD_SOURCE_LABELS["booking_form"]),
        origin_id=origin_id,
        originator=ORIGINATOR_ID,
        utm=utm,
        extra=extra,
    )


def pick_assignee(user_ids: list[int], key: str) -> int | None:
    """Stable rotation over the configured reps (same lead -> same rep on retries)."""
    if not user_ids:
        return None
    return user_ids[sum(key.encode()) % len(user_ids)]


