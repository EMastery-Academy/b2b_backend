"""B2B marketing lifecycle for ActiveCampaign (b2b_sales_academy/activcaimgn.txt, B2B section).

Split of work (user decision 2026-12-06):
  - The CRM journeys keep every sales message tied to a meeting or a deal: welcome + booking
    link, confirmations, reminders, proposal chasers, won welcome, WhatsApp, rep tasks.
  - ActiveCampaign owns marketing: solution overview, case studies, long nurture, lost-deal
    reactivation, engagement scoring and win-back. The backend only tells it what happened.

Each lifecycle event reaches ActiveCampaign twice, so automations can start on either:
  - the contact tag ``evt:<event>`` (works on every AC plan; "Tag is added" trigger), and
  - the custom event ``<event>`` with a short JSON payload (Event Tracking; "Event" trigger).

Pure and deterministic: safe to import from workflow code.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from app.modules.sales.domain.automation_matrix import Tag


class MarketingEvent(StrEnum):
    LEAD_CREATED = "lead_created"  # booking form, direct form, other B2B website forms
    DEMO_REQUESTED = "demo_requested"  # consultation booked (SA-Booked)
    DEMO_ATTENDED = "demo_attended"  # rep marked the meeting held (SA-Attended)
    DEMO_NOSHOW = "demo_noshow"  # meeting missed (SA-NoShow)
    NURTURE_STARTED = "nurture_started"  # no-show +7 days, retarget, not a lead (SA-Nurture)
    PROPOSAL_SENT = "proposal_sent"  # deal reached "proposal sent" (SA-Quote)
    DEAL_WON = "deal_won"  # SA-Won
    DEAL_LOST = "deal_lost"  # deal lost (no SA tag)
    # Segmentation round (docs/segmntations.md):
    VISITOR_KNOWN = "visitor_known"  # left an email on the landing (hero), no booking yet
    DM_INVITED = "dm_invited"  # on the invitee's contact: a colleague invited them (A05 / S10)
    DM_MEETING_BOOKED = "dm_meeting_booked"  # on the invitee's contact: the session is booked


# SA-* milestone -> lifecycle event. Applied together with the tag, so once per customer.
EVENT_FOR_TAG: dict[str, MarketingEvent] = {
    Tag.REGISTERED.value: MarketingEvent.LEAD_CREATED,
    Tag.BOOKED.value: MarketingEvent.DEMO_REQUESTED,
    Tag.ATTENDED.value: MarketingEvent.DEMO_ATTENDED,
    Tag.NOSHOW.value: MarketingEvent.DEMO_NOSHOW,
    Tag.NURTURE.value: MarketingEvent.NURTURE_STARTED,
    Tag.QUOTE.value: MarketingEvent.PROPOSAL_SENT,
    Tag.WON.value: MarketingEvent.DEAL_WON,
}


# Funnel stage tags (docs/segmntations.md, section 3). Tags accumulate, so "reached stage X"
# conditions work, e.g. S14 = stage:lead AND NOT stage:sql. stage:lead / stage:mql are set at
# intake from the segment, stage:known by the visitor endpoint, stage:expansion in AC.
STAGE_TAG_FOR_EVENT: dict[MarketingEvent, str] = {
    MarketingEvent.LEAD_CREATED: "stage:lead",
    MarketingEvent.DEMO_REQUESTED: "stage:sql",
    MarketingEvent.PROPOSAL_SENT: "stage:opportunity",
    MarketingEvent.DEAL_WON: "stage:customer",
    MarketingEvent.VISITOR_KNOWN: "stage:known",
}


def event_tag(event: MarketingEvent | str) -> str:
    """Contact tag that mirrors the event, e.g. ``evt:deal_won``."""
    return f"evt:{MarketingEvent(event).value}"


def event_data(**values: Any) -> str:
    """Compact JSON for the event payload (AC stores it as text; "contains" conditions work)."""
    clean = {k: v for k, v in values.items() if v not in (None, "")}
    return json.dumps(clean, ensure_ascii=False, separators=(",", ":"), default=str)[:1000]


# --------------------------------------------------------------------------- marketing emails

# Journey emails that are marketing rather than sales. With CRM_MARKETING_EMAILS=activecampaign
# the journeys skip them (the step logs ``skipped: activecampaign_owns_marketing``) and the
# matching ActiveCampaign automation sends its own version. Everything else stays in the journeys.
MARKETING_EMAILS = frozenset(
    {
        "nurture_1",  # matrix row 13 (B2B-01 / nurture automation in AC)
        "nurture_2",
        "nurture_3",
        "hesitant_articles",  # legacy (non-matrix) deal stage "hesitant"
        "lost_recontact",  # legacy 90-day re-contact (B2B-05 in AC: 30/60 days)
    }
)


def marketing_owned_by_activecampaign(owner: str | None) -> bool:
    """True when the journeys' marketing emails are sent elsewhere: by ActiveCampaign, or by the
    backend marketing automations ("automations", domain/marketing_automations.py)."""
    return (owner or "journeys").strip().lower() in ("activecampaign", "automations")


# --------------------------------------------------------------------------- contact fields


@dataclass(frozen=True)
class ContactField:
    perstag: str  # AC personalization tag (unique key we look fields up by)
    title: str
    type: str  # AC field type: text | textarea | date | datetime (AC has no number type)


# Created by the admin setup (POST /admin/crm/activecampaign/setup); a missing field is skipped.
CONTACT_FIELDS: tuple[ContactField, ...] = (
    ContactField("B2B_COMPANY", "B2B Company", "text"),
    ContactField("B2B_COMPANY_SIZE", "B2B Company size", "text"),
    ContactField("B2B_SALES_TEAM", "B2B Sales team size", "text"),
    ContactField("B2B_COUNTRY", "B2B Country", "text"),
    ContactField("B2B_SOURCE", "B2B Lead source", "text"),
    ContactField("B2B_UTM_CAMPAIGN", "B2B UTM campaign", "text"),
    ContactField("B2B_STAGE", "B2B Lifecycle stage", "text"),
    ContactField("B2B_OWNER", "B2B Sales owner", "text"),
    ContactField("B2B_DEAL_VALUE", "B2B Deal value", "text"),
    ContactField("B2B_LOSS_REASON", "B2B Loss reason", "text"),
    # Segmentation (domain/segmentation.py)
    ContactField("B2B_HEAT", "B2B Heat (hot/warm/cold)", "text"),
    ContactField("B2B_TIMELINE", "B2B Start timeline", "text"),
    ContactField("B2B_PLAN", "B2B Plan (start/growth/lead)", "text"),
    ContactField("B2B_ROLE", "B2B Job title", "text"),
    ContactField("B2B_DECISION_PARTNER", "B2B Decision partner", "text"),
    ContactField("B2B_SECTOR", "B2B Sector", "text"),
    ContactField("B2B_PAIN", "B2B Pain categories", "text"),
    ContactField("B2B_CHALLENGE", "B2B Challenge (their words)", "textarea"),
    ContactField("B2B_CHANNEL", "B2B First-touch channel", "text"),
    ContactField("B2B_LAST_CHANNEL", "B2B Last-touch channel", "text"),
    ContactField("B2B_UTM_SOURCE", "B2B UTM source", "text"),
    ContactField("B2B_UTM_MEDIUM", "B2B UTM medium", "text"),
    ContactField("B2B_EMAIL_TYPE", "B2B Email type (work/personal)", "text"),
    ContactField("B2B_SEGMENT", "B2B Segments (S01..)", "text"),
    ContactField("B2B_MEETING_AT", "B2B Meeting time (Riyadh)", "text"),
    ContactField("B2B_INVITED_BY", "B2B Invited by", "text"),
)
FIELD_PERSTAGS = frozenset(f.perstag for f in CONTACT_FIELDS)


def contact_fields(
    *,
    lead_row: dict[str, Any] | None,
    company: str | None = None,
    stage: MarketingEvent | str | None = None,
    owner: str | None = None,
    deal_value: Any = None,
    loss_reason: str | None = None,
    source: str | None = None,
    meeting_at: str | None = None,
) -> dict[str, str]:
    """Values for the B2B contact fields (perstag -> text); empty values are left out so a later
    event never blanks what an earlier one set."""
    row = lead_row or {}
    values: dict[str, Any] = {
        "B2B_COMPANY": company or row.get("company"),
        "B2B_COMPANY_SIZE": row.get("employees_band"),
        "B2B_SALES_TEAM": row.get("sales_employees"),
        "B2B_COUNTRY": row.get("country_name") or row.get("country_code"),
        "B2B_SOURCE": source or row.get("source"),
        "B2B_UTM_CAMPAIGN": row.get("utm_campaign"),
        "B2B_STAGE": MarketingEvent(stage).value if stage else None,
        "B2B_OWNER": owner,
        "B2B_DEAL_VALUE": _number(deal_value),
        "B2B_LOSS_REASON": loss_reason,
        "B2B_MEETING_AT": meeting_at,
    }
    return {k: str(v)[:255] for k, v in values.items() if v not in (None, "")}


def _number(value: Any) -> str | None:
    try:
        number = float(str(value))
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    return str(int(number)) if number.is_integer() else f"{number:.2f}"


# --------------------------------------------------------------------------- AC -> backend signals


@dataclass(frozen=True)
class SalesSignal:
    key: str
    title: str  # Bitrix task title ({company} filled in)
    description: str
    due_hours: int


# ActiveCampaign automations call POST /crm/webhooks/activecampaign/{key} (SALES-01, B2B-03,
# B2B-05, ENG-02); the backend turns each into a task for the lead's rep in Bitrix.
SALES_SIGNALS: dict[str, SalesSignal] = {
    s.key: s
    for s in (
        SalesSignal(
            "high_intent",
            "عميل مهتم جدًا الآن: {company}",
            "ActiveCampaign رصد اهتمامًا عاليًا (زيارات متكررة لصفحة الأسعار أو المسارات، أو نقرات على العرض). اتصل به اليوم.",
            4,
        ),
        SalesSignal(
            "reengaged",
            "عاد للتفاعل: {company}",
            "عميل خاسر أو خامل عاد يتفاعل مع رسائل التسويق أو الموقع. تواصل معه لمعرفة إن تغيرت أولوياته.",
            24,
        ),
        SalesSignal(
            "pricing_return",
            "العميل يزور الباقات الآن: {company}",
            "عميل أرسل النموذج ولم يحجز جلسته بعد، وعاد الآن لصفحة الباقات (A06 / S14). اتصل به واسأله أي باقة تناسب فريقه.",
            2,
        ),
        SalesSignal(
            "onboarding_handover",
            "عميل جديد للتهيئة: {company}",
            "تم كسب الصفقة (A08). سلّم العميل لفريق نجاح العملاء: موعد الانطلاق، المسؤول عن الفريق، وخطة أول ٣٠ يومًا.",
            24,
        ),
        SalesSignal(
            "proposal_inactive",
            "العرض بلا تفاعل: {company}",
            "لم يفتح العميل رسائل متابعة العرض منذ أيام. جرّب الاتصال أو قناة أخرى قبل أن تبرد الصفقة.",
            24,
        ),
    )
}
