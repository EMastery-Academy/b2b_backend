"""Temporal activities for the CRM journeys. They own every side effect.

Each activity re-reads the CRM (the source of truth for stages, through the neutral
``CrmProvider`` port: no vendor fields here) and every side
effect goes through ``crm.workflow_steps``: a step that already succeeded for this
workflow id is never repeated, so retries, replays and new runs of the same
journey cannot send an email, a WhatsApp message or a task twice.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from temporalio import activity
from temporalio.exceptions import ApplicationError

from app.core.config import Settings, get_settings
from app.modules.sales.domain.models import (
    LEAD_TERMINAL,
    ORIGINATOR_ID,
    Attribution,
    BookingLead,
    DealStage,
    LeadStage,
    build_lead_draft,
    pick_assignee,
    resolve_deal_stage,
    resolve_lead_stage,
    same_phone,
)
from app.modules.sales.domain.automation_matrix import MARKETING_EMAIL_KEYS, Sequence, Tag, ref_to_datetime
from app.modules.sales.domain.unsubscribe import unsubscribe_url as build_unsubscribe_url
from app.modules.sales.domain.policies import BusinessCalendar
from app.modules.sales.domain.whatsapp_catalog import (
    NURTURE_TAG,
    SENDPULSE_TAG,
    TemplateNotUsable,
    WhatsAppTemplate,
    build_components,
    parse_overrides,
)
from app.modules.sales.domain.marketing import (
    EVENT_FOR_TAG,
    MARKETING_EMAILS,
    STAGE_TAG_FOR_EVENT,
    MarketingEvent,
    contact_fields,
    event_data,
    event_tag,
    marketing_owned_by_activecampaign,
)
from app.modules.sales.domain.segmentation import LeadSegment, lead_segment, with_utm
from app.modules.sales.domain.whatsapp_catalog import resolve as resolve_whatsapp
from app.modules.integrations.infrastructure.activecampaign.client import (
    ActiveCampaignError,
    ActiveCampaignNotConfigured,
    sync_b2b_contact,
)
from app.modules.integrations.infrastructure.activecampaign.client import parse_tags as parse_ac_tags
from app.core.errors import IntegrationUnavailableError
from app.modules.integrations.application.ports import CrmProvider
from app.modules.integrations.domain.errors import CrmCapabilityUnavailable, CrmError, CrmNotConfigured
from app.modules.integrations.domain.models import (
    CrmRecord,
    CrmUser,
    CustomField,
    EmailActivity,
    EntityKind,
    EntityRef,
    RecordChanges,
    TaskDraft,
)
from app.modules.integrations.infrastructure.registry import get_crm_provider
from app.modules.sales.application.crm import (
    custom_list,
    custom_text,
    custom_value,
    deal_ref,
    int_id,
    is_truthy,
    lead_field_codes,
    lead_ref,
    record_link,
    ref,
)
from app.modules.sales.infrastructure.database import crm_session
from app.modules.sales.infrastructure.emails import (
    SalesEmailContext,
    arabic_date,
    arabic_time,
    build_sales_email,
)
from app.modules.sales.infrastructure.repositories import CrmRepository
from app.modules.integrations.infrastructure.sendpulse.client import (
    SendPulseClient,
    SendPulseError,
    SendPulseNotConfigured,
    get_sendpulse_client,
    normalize_phone,
)
from app.modules.sales.infrastructure.temporal import (
    deal_workflow_id,
    get_crm_starter,
    lead_workflow_id,
)

logger = logging.getLogger("app.crm.activities")

DEFAULT_STATUS_FOR = {
    LeadStage.NEW: "NEW",
    LeadStage.CONTACT_ATTEMPT: "IN_PROCESS",
    LeadStage.QUALIFIED: "PROCESSED",
}


def _settings() -> Settings:
    return get_settings()


def _crm() -> CrmProvider:
    try:
        return get_crm_provider(_settings())
    except (CrmNotConfigured, IntegrationUnavailableError) as exc:
        raise ApplicationError(str(exc), type="CrmNotConfigured", non_retryable=True) from None


def _assignees(settings: Settings) -> list[int]:
    return [int(part) for part in re.split(r"[,\s]+", settings.crm_assignee_user_ids or "") if part.strip().isdigit()]


def _whatsapp_overrides(settings: Settings) -> dict[str, dict[str, str]]:
    return parse_overrides(settings.crm_whatsapp_templates)


def _is_production(settings: Settings) -> bool:
    return settings.environment.lower() in {"production", "prod"}


def _digits(value: str | None) -> str:
    return re.sub(r"\D", "", value or "")


def _test_recipient_allowed(settings: Settings, value: str | None) -> bool:
    """Outside production, customer messages go only to CRM_TEST_RECIPIENTS."""
    if _is_production(settings):
        return True
    if not value:
        return False
    allowed = [item.strip().lower() for item in (settings.crm_test_recipients or "").split(",") if item.strip()]
    if "@" in value:
        return value.strip().lower() in allowed
    return any(same_phone(item, value) for item in allowed if "@" not in item)


def _crm_url(entity: str, entity_id: int | str) -> str:
    return record_link(_crm(), ref(entity, entity_id))


def _parse_crm_datetime(value: Any) -> datetime | None:
    """A CRM date-time (ISO, or the portal's dd.mm.yyyy) in UTC; naive values are Riyadh time."""
    if isinstance(value, datetime):
        parsed = value if value.tzinfo else value.replace(tzinfo=BusinessCalendar().tz)
        return parsed.astimezone(timezone.utc)
    if isinstance(value, (list, tuple)):
        value = next((item for item in value if item), None)
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        for fmt in ("%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M", "%d/%m/%Y %H:%M"):
            try:
                parsed = datetime.strptime(value.strip(), fmt).replace(tzinfo=BusinessCalendar().tz)
                break
            except ValueError:
                continue
        else:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=BusinessCalendar().tz)
    return parsed.astimezone(timezone.utc)


def _iso_or_none(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _riyadh(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(BusinessCalendar().tz).strftime("%Y-%m-%d %H:%M")


async def _stage_map(entity: str) -> dict[str, str]:
    async with crm_session() as session:
        return await CrmRepository(session).stage_map(entity)


# =========================================================================== lead


def _booking_from_row(row: dict[str, Any]) -> BookingLead:
    return BookingLead(
        company=row["company"] or "",
        full_name=row["full_name"] or "",
        phone=row["phone"] or "",
        email=row["email"] or "",
        employees_band=row["employees_band"] or "",
        sales_employees=int(row["sales_employees"] or 0),
        country_code=(row["country_code"] or "").strip(),
        country_name=row["country_name"] or "",
        website=row["website"],
        source=row["source"],
        attribution=Attribution(
            utm_source=row["utm_source"],
            utm_medium=row["utm_medium"],
            utm_campaign=row["utm_campaign"],
            utm_content=row["utm_content"],
            utm_term=row["utm_term"],
            gclid=row.get("gclid"),
            fbclid=row.get("fbclid"),
            referrer=row.get("referrer"),
            landing_path=row.get("landing_path"),
        ),
    )


def _segment(settings: Settings, row: dict[str, Any] | None) -> LeadSegment | None:
    """The lead's segment, or None when segmentation is off or the row is unknown."""
    if not getattr(settings, "crm_segmentation_enabled", True) or not row:
        return None
    try:
        return lead_segment(row)
    except Exception:  # noqa: BLE001 - segmentation must never block a journey
        logger.exception("crm_segment_failed")
        return None


def _senior_ids(settings: Settings) -> list[int]:
    return [int(part) for part in re.split(r"[,\s]+", getattr(settings, "crm_senior_user_ids", "") or "") if part.strip().isdigit()]


@activity.defn
async def crm_load_lead(lead_id: str) -> dict:
    """Make sure the lead exists in the CRM (create it once), then return its snapshot."""
    settings = _settings()
    crm = _crm()
    async with crm_session() as session:
        repo = CrmRepository(session)
        row = await repo.get_lead(lead_id)
        if row is None:
            raise ApplicationError(f"CRM lead not found: {lead_id}", type="CrmLeadNotFound", non_retryable=True)
        segment = _segment(settings, row)
        bitrix_id = row["bitrix_lead_id"]
        created = False
        if bitrix_id is None:
            # Idempotent across retries: a previous attempt may have created it already.
            found = await crm.find_by_origin(EntityKind.LEAD, lead_id, originator=ORIGINATOR_ID)
            bitrix_id = int(found) if found else None
            if bitrix_id is None:
                # S05: «ريادة» (100+) leads go to the senior advisors when CRM_SENIOR_USER_IDS is set.
                pool = (_senior_ids(settings) if segment and segment.plan == "lead" else []) or _assignees(settings)
                assignee = pick_assignee(pool, lead_id)
                bitrix_id = int(
                    await crm.create_lead(
                        build_lead_draft(
                            _booking_from_row(row),
                            origin_id=lead_id,
                            assigned_user_id=assignee,
                            segment=segment,
                            codes=lead_field_codes(settings),
                        )
                    )
                )
                created = True
                if segment is not None:
                    try:  # A01 step 5: the rep sees the segment on the timeline right away
                        await crm.add_note(lead_ref(bitrix_id), segment.brief_text())
                    except CrmError as exc:
                        logger.warning("crm_segment_comment_failed", extra={"error": str(exc)[:200]})
            await repo.update_lead(lead_id, bitrix_lead_id=bitrix_id)
        record = await crm.get(lead_ref(bitrix_id))
        status_id = record.status if record else None
        stage = resolve_lead_stage(status_id, await repo.stage_map("lead"), record.stage_group if record else None)
        assigned = int_id(record.assignee_id) if record else None
        await repo.update_lead(
            lead_id,
            status="running",
            stage=stage.value if stage else None,
            assigned_user_id=assigned,
            workflow_id=lead_workflow_id(lead_id),
        )
        await repo.upsert_execution(
            lead_workflow_id(lead_id),
            kind="lead",
            lead_id=lead_id,
            bitrix_entity_id=int(bitrix_id),
            stage=stage.value if stage else None,
            bitrix_stage_id=status_id,
            current_step="loaded",
        )
    return {
        "lead_id": lead_id,
        "bitrix_lead_id": int(bitrix_id),
        "created": created,
        "stage": stage.value if stage else None,
        "status_id": status_id,
        "assigned_user_id": assigned,
        "has_email": bool((record.email if record else None) or row["email"]),
        **_journey_config(settings),
        **_segment_config(segment),
    }


def _segment_config(segment: LeadSegment | None) -> dict[str, Any]:
    """Segment-driven timing for the lead journey (A02). Absent keys = the old behaviour, which
    keeps journeys started before this change deterministic on replay."""
    if segment is None or segment.heat is None:
        return {}
    return {
        "heat": segment.heat,
        "decider": segment.decider,
        "first_contact_hours": segment.first_contact_hours,
        "hot_escalation_hours": segment.hot_escalation_hours,
    }


def _journey_config(settings: Settings) -> dict[str, Any]:
    """Settings the workflows need, read once per run (workflow code must stay deterministic)."""
    scale = 1.0 if _is_production(settings) else max(1.0, float(settings.crm_time_scale or 1.0))
    return {
        "matrix_only": bool(settings.crm_matrix_only),
        "time_scale": scale,
        "meeting_minutes": int(settings.crm_meeting_duration_minutes),
    }


@activity.defn
async def crm_sync_lead(lead_id: str) -> dict:
    """Current stage from the CRM; also refreshes the local projection."""
    crm = _crm()
    async with crm_session() as session:
        repo = CrmRepository(session)
        row = await repo.get_lead(lead_id)
        if row is None or row["bitrix_lead_id"] is None:
            raise ApplicationError(f"CRM lead not linked: {lead_id}", type="CrmLeadNotFound", non_retryable=True)
        record = await crm.get(lead_ref(row["bitrix_lead_id"]))
        if record is None:
            # Deleted in the CRM: treat as junk so the journey stops.
            stage: LeadStage | None = LeadStage.JUNK
        else:
            stage = resolve_lead_stage(record.status, await repo.stage_map("lead"), record.stage_group)
        status_id = record.status if record else None
        await repo.update_lead(
            lead_id,
            stage=stage.value if stage else None,
            assigned_user_id=int_id(record.assignee_id) if record else None,
        )
        await repo.upsert_execution(
            lead_workflow_id(lead_id),
            kind="lead",
            stage=stage.value if stage else None,
            bitrix_stage_id=status_id,
        )
    settings = _settings()
    meeting_at = _parse_crm_datetime(custom_value(record, CustomField.MEETING_AT))
    return {
        "stage": stage.value if stage else None,
        "status_id": status_id,
        "meeting_at": meeting_at.isoformat() if meeting_at else None,
        "missed": str(status_id or "") in _missed_status_ids(settings),
    }


@activity.defn
async def crm_lead_converted(lead_id: str) -> int | None:
    """Link the deal the CRM created on conversion and make sure its journey runs."""
    crm = _crm()
    async with crm_session() as session:
        repo = CrmRepository(session)
        row = await repo.get_lead(lead_id)
        if row is None or row["bitrix_lead_id"] is None:
            return None
        deals = await crm.deals_for_lead(str(row["bitrix_lead_id"]))
        if not deals:
            return None
        deal_id = int(deals[0].ref.id)
        await repo.update_lead(lead_id, bitrix_deal_id=deal_id)
    starter = await get_crm_starter(_settings())
    await starter.signal_deal_journey(deal_id)
    return deal_id


@activity.defn
async def crm_finish_execution(workflow_id: str, kind: str, status: str, step: str) -> None:
    async with crm_session() as session:
        repo = CrmRepository(session)
        await repo.upsert_execution(workflow_id, kind=kind, status=status, current_step=step)
        if kind == "lead" and workflow_id.startswith("crm-lead-"):
            await repo.update_lead(workflow_id.removeprefix("crm-lead-"), status="completed")


@activity.defn
async def crm_mark_execution(workflow_id: str, kind: str, values: dict) -> None:
    next_run_at = values.get("next_run_at")
    async with crm_session() as session:
        await CrmRepository(session).upsert_execution(
            workflow_id,
            kind=kind,
            stage=values.get("stage"),
            bitrix_stage_id=values.get("bitrix_stage_id"),
            bitrix_entity_id=values.get("bitrix_entity_id"),
            current_step=values.get("current_step"),
            status=values.get("status", "waiting"),
            next_run_at=datetime.fromisoformat(next_run_at) if next_run_at else None,
        )


# =========================================================================== deal


@activity.defn
async def crm_sync_deal(bitrix_deal_id: int) -> dict:
    settings = _settings()
    crm = _crm()
    record = await crm.get(deal_ref(bitrix_deal_id))
    if record is None:
        return {"exists": False, "tracked": False, "stage": None}
    category = int(record.pipeline) if str(record.pipeline or "").isdigit() else 0
    async with crm_session() as session:
        repo = CrmRepository(session)
        stage = resolve_deal_stage(record.status, await repo.stage_map("deal"), record.stage_group)
        lead_row = None
        if int_id(record.lead_id):
            lead_row = await repo.get_lead_by_bitrix(int(record.lead_id))
            if lead_row is not None and lead_row["bitrix_deal_id"] is None:
                await repo.update_lead(lead_row["lead_id"], bitrix_deal_id=int(bitrix_deal_id))
        if lead_row is None:
            lead_row = await repo.get_lead_by_deal(int(bitrix_deal_id))
        # The CRM is shared: follow the Sales Academy pipeline, or (with no pipeline
        # configured) only deals converted from our own leads.
        if settings.crm_deal_category_id is not None:
            tracked = category == settings.crm_deal_category_id
        else:
            tracked = lead_row is not None
        if tracked:
            await repo.upsert_execution(
                deal_workflow_id(bitrix_deal_id),
                kind="deal",
                lead_id=str(lead_row["lead_id"]) if lead_row else None,
                bitrix_entity_id=int(bitrix_deal_id),
                bitrix_stage_id=record.status,
            )
    meeting_at = _parse_crm_datetime(custom_value(record, CustomField.DEAL_MEETING_AT))
    return {
        "exists": True,
        "tracked": tracked,
        "stage": stage.value if stage else None,
        "stage_id": record.status,
        "meeting_at": meeting_at.isoformat() if meeting_at else None,
        "proposal_url": custom_text(record, CustomField.PROPOSAL_URL),
        "loss_reason": custom_text(record, CustomField.LOSS_REASON),
        "lead_id": str(lead_row["lead_id"]) if lead_row else None,
        "meeting_field": settings.crm_meeting_field,
        "loss_field": settings.crm_loss_reason_field,
        "stage_moved_at": _iso_or_none(_parse_crm_datetime(record.stage_changed_at or record.created_at)),
        **_journey_config(settings),
    }


# =========================================================================== side effects


@dataclass
class _Target:
    entity: str  # "lead" | "deal"
    bitrix_id: int  # the CRM record id (column names kept from the B2C backend)
    record: CrmRecord | None
    lead_row: dict[str, Any] | None
    customer_email: str | None
    customer_phone: str | None
    customer_name: str
    company: str | None
    assigned_user_id: int | None


async def _load_target(entity: str, bitrix_id: int, lead_id: str | None) -> _Target:
    crm = _crm()
    async with crm_session() as session:
        repo = CrmRepository(session)
        lead_row = await repo.get_lead(lead_id) if lead_id else None
        if entity == "lead":
            record = await crm.get(lead_ref(bitrix_id))
            if lead_row is None:
                lead_row = await repo.get_lead_by_bitrix(bitrix_id)
            email = (record.email if record else None) or (lead_row or {}).get("email")
            phone = (record.phone if record else None) or (lead_row or {}).get("phone")
            name = (record.first_name if record else None) or (lead_row or {}).get("full_name") or ""
            company = (record.company or record.title if record else None) or (lead_row or {}).get("company")
        else:
            record = await crm.get(deal_ref(bitrix_id))
            if lead_row is None:
                lead_row = await repo.get_lead_by_deal(bitrix_id)
            contact = None
            if record is not None and int_id(record.contact_id):
                contact = await crm.get(EntityRef(EntityKind.CONTACT, str(record.contact_id)))
            email = (contact.email if contact else None) or (lead_row or {}).get("email")
            phone = (contact.phone if contact else None) or (lead_row or {}).get("phone")
            name = (contact.first_name if contact else None) or (lead_row or {}).get("full_name") or ""
            company = (lead_row or {}).get("company") or (record.title if record else None)
    first_name = str(name).split()[0] if str(name).split() else "بك"
    return _Target(
        entity=entity,
        bitrix_id=bitrix_id,
        record=record,
        lead_row=lead_row,
        customer_email=email,
        customer_phone=phone,
        customer_name=first_name,
        company=company,
        assigned_user_id=int_id(record.assignee_id) if record else None,
    )


async def _user(user_id: int | None) -> CrmUser | None:
    """A CRM user (the provider falls back to CRM_USERS when the endpoint cannot read users)."""
    if not user_id:
        return None
    try:
        return await _crm().get_user(str(user_id))
    except CrmError as exc:
        logger.warning("crm_user_lookup_failed", extra={"user_id": user_id, "code": exc.code})
        return None


def _user_name(user: CrmUser | None) -> str | None:
    return (user.name or "").strip() or None if user else None


def _user_email(user: CrmUser | None) -> str | None:
    return (user.email or "").strip() or None if user else None


async def _email_context(target: _Target, settings: Settings, extra: dict[str, Any]) -> SalesEmailContext:
    rep = await _user(target.assigned_user_id)
    row = target.lead_row or {}
    meeting = extra.get("meeting_at")
    return SalesEmailContext(
        recipient_name=target.customer_name,
        company=target.company,
        rep_name=_user_name(rep),
        rep_email=_user_email(rep),
        rep_phone=(rep.phone if rep else None) or None,
        employees_band=row.get("employees_band"),
        sales_employees=row.get("sales_employees"),
        country=row.get("country_name") or row.get("country_code"),
        phone=target.customer_phone,
        email=target.customer_email,
        meeting_at=_riyadh(datetime.fromisoformat(meeting)) if meeting else None,
        meeting_date=arabic_date(_riyadh_dt(meeting)) if meeting else None,
        meeting_time=arabic_time(_riyadh_dt(meeting)) if meeting else None,
        partner_logo_url=_partner_logo(target, settings),
        meeting_link=_meeting_link(target, settings),
        calendar_url=_calendar_url(meeting, settings, _meeting_link(target, settings)),
        proposal_url=extra.get("proposal_url"),
        booking_url=_tracked(_booking_url(target, settings), "email", extra.get("template")),
        links={k: _tracked(v, "email", extra.get("template"), k) or v for k, v in _content_links(settings).items()},
        crm_url=_crm_url(target.entity, target.bitrix_id),
        source=row.get("source"),
        utm_campaign=row.get("utm_campaign"),
        extra={**extra, "segment_rows": (seg.brief() if (seg := _segment(settings, row)) else []), "first_contact_hours": seg.first_contact_hours if seg and seg.heat else None, "contact_name": (target.record.full_name if target.record else "") or row.get("full_name")},
        videos=video_links(settings),
        unsubscribe_url=_unsubscribe_url(settings, extra.get("template"), target.customer_email),
    )


def video_links(settings: Settings) -> dict[str, str]:
    """CRM_VIDEO_LINKS: {slot: https URL}; anything else is dropped."""
    try:
        raw = json.loads(settings.crm_video_links or "{}")
    except ValueError:
        logger.warning("crm_video_links_invalid_json")
        return {}
    return {str(k): str(v) for k, v in raw.items() if str(v).startswith("https://")} if isinstance(raw, dict) else {}


def _unsubscribe_url(settings: Settings, template: str | None, email: str | None) -> str | None:
    if template not in MARKETING_EMAIL_KEYS:
        return None
    return build_unsubscribe_url(settings.api_public_base_url, settings.crm_unsubscribe_secret, email)


async def _unsubscribed(email: str | None) -> bool:
    if not email:
        return False
    async with crm_session() as session:
        return await CrmRepository(session).email_has_tag(email, Tag.UNSUBSCRIBED.value)


def _tracked(url: str | None, medium: str, template: str | None, content: str | None = None) -> str | None:
    """Our own landing links in journey messages carry UTM tags, so a visit (and a later
    booking) from an email or WhatsApp is attributed to the CRM journey that sent it."""
    return with_utm(url, source="crm_journey", medium=medium, campaign=template or None, content=content)


def _riyadh_dt(meeting: str) -> datetime:
    return datetime.fromisoformat(meeting).astimezone(BusinessCalendar().tz)


def _partner_logo(target: "_Target", settings: Settings) -> str | None:
    if target.entity != "deal":
        return None
    url = custom_text(target.record, CustomField.PARTNER_LOGO)
    return url if url and url.startswith("https://") else None


def _meeting_link(target: "_Target", settings: Settings) -> str | None:
    link = custom_text(target.record, CustomField.MEETING_LINK)
    return link if link and link.startswith(("http://", "https://")) else None


def _calendar_url(meeting: str | None, settings: Settings, link: str | None) -> str | None:
    """Google Calendar "add event" link for the discovery meeting."""
    from urllib.parse import urlencode

    if not meeting:
        return None
    start = datetime.fromisoformat(meeting).astimezone(timezone.utc)
    end = start + timedelta(minutes=settings.crm_meeting_duration_minutes)
    stamp = "%Y%m%dT%H%M%SZ"
    query = {
        "action": "TEMPLATE",
        "text": "جلسة أكاديمية المبيعات — ماستري أكاديمي للأعمال",
        "dates": f"{start.strftime(stamp)}/{end.strftime(stamp)}",
        "details": f"رابط الدخول: {link}" if link else "جلسة تعريفية مع خبير المبيعات (٣٠ دقيقة)",
    }
    if link:
        query["location"] = link
    return "https://calendar.google.com/calendar/render?" + urlencode(query)


def _booking_url(target: "_Target", settings: Settings) -> str | None:
    """The lead's own booking link (e.g. "Personalized_link") when filled, else CRM_BOOKING_URL."""
    if target.entity == "lead":
        link = custom_text(target.record, CustomField.BOOKING_LINK)
        if link and link.startswith(("http://", "https://")):
            return link
    return settings.crm_booking_url or None


def _content_links(settings: Settings) -> dict[str, str]:
    try:
        raw = json.loads(settings.crm_content_links or "{}")
    except ValueError:
        logger.warning("crm_content_links_invalid_json")
        return {}
    return {str(k): str(v) for k, v in raw.items() if str(v).startswith(("http://", "https://"))}


async def _send_email(settings: Settings, to_email: str, key: str, ctx: SalesEmailContext) -> str:
    from app.modules.messaging.application.services import NotificationService
    from app.modules.messaging.infrastructure.resend_adapter import (
        ResendEmailSender,
    )

    if not settings.notifications_enabled:
        raise _Skip("notifications_disabled")
    email = build_sales_email(settings, key, to_email=to_email, ctx=ctx)
    return await NotificationService(ResendEmailSender(settings)).send(email)


class _RepMailboxUnavailable(Exception):
    """The email cannot go out from the rep's CRM mailbox; use the central sender."""


async def _send_from_rep_mailbox(
    crm: CrmProvider, cmd: dict[str, Any], target: "_Target", settings: Settings, key: str, ctx: SalesEmailContext
) -> str:
    """Send a customer email from the responsible rep's mailbox connected to the CRM, logged
    on the record's timeline.

    Idempotent: the email carries origin = hash(workflow, step); it is looked up before sending
    and again after any error, so a timeout never produces a second email.
    """
    import hashlib

    if not crm.capabilities.rep_mailbox_email:
        raise _RepMailboxUnavailable("provider_has_no_rep_mailbox")
    rep = await _user(target.assigned_user_id)
    rep_email = _user_email(rep) or ""
    if not target.assigned_user_id or not rep_email:
        raise _RepMailboxUnavailable("no_rep_email")
    if target.entity == "deal" and not int_id(target.record.contact_id if target.record else None):
        raise _RepMailboxUnavailable("deal_without_contact")
    origin = hashlib.sha1(f"{cmd['workflow_id']}|{cmd['step_key']}".encode()).hexdigest()
    existing = await crm.find_email_by_origin(origin)
    if existing:
        return existing
    email = build_sales_email(settings, key, to_email=target.customer_email, ctx=ctx)
    name = _user_name(rep) or rep_email
    try:
        return await crm.send_email(
            EmailActivity(
                ref=ref(target.entity, target.bitrix_id),
                to_email=target.customer_email or "",
                to_name=target.customer_name,
                from_user_id=str(target.assigned_user_id),
                from_address=f"{name} <{rep_email}>",
                subject=email.subject,
                html=email.html,
                origin_id=origin,
                contact_id=target.record.contact_id if target.record and target.entity == "deal" else None,
            )
        )
    except CrmError as exc:
        # The CRM may have created (and sent) it before failing: never send a second copy.
        existing = await crm.find_email_by_origin(origin)
        if existing:
            return existing
        raise _RepMailboxUnavailable(f"{exc.code}: {str(exc)[:160]}") from None


# =========================================================================== WhatsApp (SendPulse)

def _sendpulse(settings: Settings) -> SendPulseClient:
    try:
        return get_sendpulse_client(settings)
    except SendPulseNotConfigured as exc:
        raise _Skip("sendpulse_not_configured") from exc


def _missed_status_ids(settings: Settings) -> set[str]:
    return {part.strip() for part in (settings.crm_lead_missed_status_ids or "").split(",") if part.strip()}


def _whatsapp_key(params: dict[str, Any], target: "_Target", settings: Settings) -> str:
    key = str(params["template"])
    if key == "meeting_reschedule":
        missed = str((target.record.status if target.record else None) or "") in _missed_status_ids(settings)
        return "meeting_missed" if missed else "meeting_postponed"
    if key == "meeting_confirmed" and params.get("moved"):
        return "meeting_moved"
    return key


def _meeting_from(target: "_Target", settings: Settings, params: dict[str, Any]) -> datetime | None:
    if params.get("meeting_at"):
        return datetime.fromisoformat(str(params["meeting_at"]))
    key = CustomField.MEETING_AT if target.entity == "lead" else CustomField.DEAL_MEETING_AT
    return _parse_crm_datetime(custom_value(target.record, key))


async def _whatsapp_values(target: "_Target", settings: Settings, params: dict[str, Any]) -> dict[str, str | None]:
    rep = await _user(target.assigned_user_id)
    meeting = _meeting_from(target, settings, params)
    values: dict[str, str | None] = {
        "first_name": target.customer_name,
        "rep_name": _user_name(rep) or "فريق ماستري أكاديمي للأعمال",
        "company": target.company or "شركتكم",
        "booking_url": _booking_url(target, settings),
        "booking_path": settings.crm_whatsapp_booking_path,
        "meeting_at": _riyadh(meeting),
        "meeting_when": params.get("when") or "قريبًا",
        # No link = the template is skipped (never a placeholder in place of a link); see _send_whatsapp.
        "meeting_link": _meeting_link(target, settings),
        "meeting_time": meeting.astimezone(BusinessCalendar().tz).strftime("%H:%M") if meeting else None,
        "header_image_url": settings.crm_whatsapp_booked_image_url,
    }
    for name, url in _content_links(settings).items():
        values[f"link:{name}"] = url
    return values


async def _send_whatsapp(crm: CrmProvider, target: "_Target", settings: Settings, params: dict[str, Any]) -> str:
    """Send one approved template through the SendPulse API (no retry: never twice)."""
    if not settings.crm_whatsapp_enabled:
        raise _Skip("whatsapp_disabled")
    key = _whatsapp_key(params, target, settings)
    entry: WhatsAppTemplate | None = resolve_whatsapp(key, _whatsapp_overrides(settings))
    if entry is None:
        raise _Skip(f"no_whatsapp_template_for_{key}")
    phone = normalize_phone(target.customer_phone)
    if not phone:
        raise _Skip("no_customer_phone")
    if not _test_recipient_allowed(settings, target.customer_phone):
        raise _Skip("not_in_test_recipients")
    client = _sendpulse(settings)
    values = await _whatsapp_values(target, settings, params)
    try:
        templates = await client.templates_by_key()
    except SendPulseError as exc:
        # Reading templates failed (nothing was sent): the activity retries.
        raise ApplicationError(f"SendPulse templates unavailable: {exc}", type="CrmWhatsAppUnavailable") from None
    # A matrix template (sa_*) not approved yet falls back to the approved template it replaces.
    reasons: list[str] = []
    components = None
    candidate: WhatsAppTemplate | None = entry
    while candidate is not None:
        try:
            components = build_components(candidate, templates.get((candidate.name, candidate.language)), values)
            entry = candidate
            break
        except TemplateNotUsable as exc:
            reasons.append(str(exc))
            candidate = resolve_whatsapp(candidate.fallback, _whatsapp_overrides(settings)) if candidate.fallback else None
    if components is None:
        if any("missing_value:meeting_link" in reason for reason in reasons):
            await _ask_for_meeting_link(crm, target, settings, key)
        raise _Skip(" | ".join(reasons))
    try:
        message = await client.send_template(phone=phone, name=entry.name, language=entry.language, components=components)
    except SendPulseError as exc:
        # Not retried: a timeout may already have delivered it. Recorded as a failed step.
        raise ApplicationError(f"WhatsApp not sent: {exc}", type="CrmWhatsAppFailed", non_retryable=True) from None

    message_id = str(message.get("id") or "")
    contact_id = str(message.get("contact_id") or "") or None
    if contact_id:
        try:
            await client.add_tags(contact_id, [SENDPULSE_TAG])
        except SendPulseError:
            logger.warning("crm_whatsapp_tag_failed", extra={"entity": target.entity, "id": target.bitrix_id})
    now = datetime.now(timezone.utc)
    lead_row = target.lead_row or {}
    try:
        async with crm_session() as session:
            await CrmRepository(session).record_whatsapp_send(
                phone=phone,
                sendpulse_contact_id=contact_id,
                lead_id=str(lead_row.get("lead_id") or "") or None,
                bitrix_lead_id=target.bitrix_id if target.entity == "lead" else lead_row.get("bitrix_lead_id"),
                bitrix_deal_id=target.bitrix_id if target.entity == "deal" else lead_row.get("bitrix_deal_id"),
                template=entry.name,
                sent_at=now,
                watch_until=now + timedelta(days=settings.crm_whatsapp_watch_days),
            )
    except Exception:
        # The message is out; failing here would mark the step failed and hide that.
        logger.exception("crm_whatsapp_watch_record_failed", extra={"entity": target.entity, "id": target.bitrix_id})
    try:
        await crm.add_note(
            ref(target.entity, target.bitrix_id),
            f"💬 أُرسلت رسالة واتساب «{entry.name}» ({key}) إلى {phone} عبر SendPulse.",
        )
    except CrmError:
        logger.warning("crm_whatsapp_comment_failed", extra={"entity": target.entity, "id": target.bitrix_id})
    return f"sendpulse:{message_id or contact_id or 'sent'}"


async def _ask_for_meeting_link(crm: CrmProvider, target: "_Target", settings: Settings, key: str) -> None:
    """A meeting WhatsApp could not go out because the lead/deal has no Meet link: tell the rep."""
    field = settings.crm_meeting_link_field or "(CRM_MEETING_LINK_FIELD غير مضبوط)"
    try:
        await crm.add_note(
            ref(target.entity, target.bitrix_id),
            (
                f"📌 لم تُرسل رسالة الواتساب «{key}» لأن رابط الاجتماع غير موجود. أضف رابط Google Meet في "
                f"الحقل {field} لتصل الرسائل القادمة للعميل."
            ),
        )
    except CrmError:
        logger.warning("crm_meeting_link_comment_failed", extra={"entity": target.entity, "id": target.bitrix_id})


async def _subscribe_nurture(target: "_Target", settings: Settings) -> str:
    """Long nurture lives in SendPulse: tag the WhatsApp contact (only if it already exists —
    tagging never creates a contact) and, when configured, add the email to the mailing list."""
    if not (
        _test_recipient_allowed(settings, target.customer_email)
        or _test_recipient_allowed(settings, target.customer_phone)
    ):
        raise _Skip("not_in_test_recipients")
    client = _sendpulse(settings)
    done: list[str] = []
    phone = normalize_phone(target.customer_phone)
    if settings.crm_whatsapp_enabled and phone:
        contact = await client.contact_by_phone(phone)
        if contact:
            await client.add_tags(str(contact["id"]), [NURTURE_TAG])
            done.append(f"tag:{NURTURE_TAG}")
    if settings.crm_sendpulse_nurture_book_id and target.customer_email:
        await client.add_to_mailing_list(
            settings.crm_sendpulse_nurture_book_id, email=target.customer_email, name=target.customer_name
        )
        done.append(f"list:{settings.crm_sendpulse_nurture_book_id}")
    if not done:
        raise _Skip("no_sendpulse_contact_or_list")
    return ",".join(done)



class _Skip(Exception):
    """The step is deliberately not executed (no recipient, not configured, test filter)."""


async def _send_via_sendpulse(settings: Settings, to_email: str, key: str, ctx: SalesEmailContext) -> str:
    """Customer email through the SendPulse SMTP API (never retried: a timeout may have sent it)."""
    if not settings.crm_email_from:
        raise _ProviderUnavailable("CRM_EMAIL_FROM (a SendPulse sender) is not configured")
    email = build_sales_email(settings, key, to_email=to_email, ctx=ctx)
    client = _sendpulse(settings)
    try:
        message_id = await client.send_email(
            to_email=to_email,
            to_name=ctx.recipient_name,
            from_email=email.from_email,
            from_name=email.from_name,
            subject=email.subject,
            html=email.html,
            text=email.text,
            reply_to=email.reply_to,
        )
    except SendPulseError as exc:
        if exc.code in {"HTTP_401", "HTTP_403"}:
            # Refused before sending (e.g. SMTP not activated on the account): safe to fall back.
            raise _ProviderUnavailable(f"sendpulse {exc.code}: {str(exc)[-120:]}") from None
        raise ApplicationError(f"Email not sent: {exc}", type="CrmEmailFailed", non_retryable=True) from None
    return f"sendpulse-email:{message_id}"


class _ProviderUnavailable(Exception):
    """The email provider refused the request without sending: use the central Resend sender."""


def _nurture3_content(settings: Settings) -> dict[str, Any] | None:
    try:
        content = json.loads(settings.crm_nurture_email3 or "{}")
    except ValueError:
        return None
    return content if isinstance(content, dict) and content.get("subject") and content.get("lines") else None


async def _apply_tag(crm: CrmProvider, cmd: dict[str, Any], target: "_Target", settings: Settings, params: dict[str, Any]) -> str:
    """SA-* tag: backend DB (always; also the once-per-customer guard), then the SendPulse contact
    and the CRM tags field. ``already_tagged`` (skipped) tells the journey the milestone was
    already handled, e.g. by the other journey."""
    tag = str(params["tag"])
    lead_row = target.lead_row or {}
    lead_id = str(lead_row.get("lead_id") or cmd.get("lead_id") or "") or None
    subject_key = f"lead:{lead_id}" if lead_id else f"{target.entity}:{target.bitrix_id}"
    async with crm_session() as session:
        created = await CrmRepository(session).add_tag(
            subject_key=subject_key,
            tag=tag,
            lead_id=lead_id,
            bitrix_lead_id=target.bitrix_id if target.entity == "lead" else lead_row.get("bitrix_lead_id"),
            bitrix_deal_id=target.bitrix_id if target.entity == "deal" else lead_row.get("bitrix_deal_id"),
            email=target.customer_email,
            phone=normalize_phone(target.customer_phone),
            matrix_row=params.get("row"),
        )
    if not created:
        raise _Skip("already_tagged")
    done = [f"db:{tag}"]
    external = _test_recipient_allowed(settings, target.customer_email) or _test_recipient_allowed(
        settings, target.customer_phone
    )
    if external and settings.crm_whatsapp_enabled:
        try:
            client = _sendpulse(settings)
            phone = normalize_phone(target.customer_phone)
            contact = await client.contact_by_phone(phone) if phone else None
            if contact:
                await client.add_tags(str(contact["id"]), [tag])
                done.append("sendpulse")
            if tag == "SA-Nurture" and settings.crm_sendpulse_nurture_book_id and target.customer_email:
                await client.add_to_mailing_list(
                    settings.crm_sendpulse_nurture_book_id, email=target.customer_email, name=target.customer_name
                )
                done.append(f"list:{settings.crm_sendpulse_nurture_book_id}")
        except (_Skip, SendPulseError) as exc:
            logger.warning("crm_tag_sendpulse_failed", extra={"tag": tag, "error": str(exc)[:200]})
    if external and settings.activecampaign_b2b_enabled and target.customer_email:
        if await _tag_activecampaign(settings, target, tag):
            done.append("activecampaign")
    if await _marketing_hook(settings, target, tag, cmd):
        done.append("automations")
    if settings.crm_tags_field:  # the CRM tags field is configured on this portal
        values = custom_list(target.record, CustomField.TAGS)
        if tag not in values:
            values.append(tag)
            try:
                await crm.update(ref(target.entity, target.bitrix_id), RecordChanges(custom={CustomField.TAGS.value: values}))
                done.append(crm.name)
            except CrmError as exc:
                logger.warning("crm_tag_bitrix_failed", extra={"tag": tag, "error": str(exc)[:200]})
    return ",".join(done)


async def _tag_activecampaign(settings: Settings, target: "_Target", tag: str) -> bool:
    """Mirror one SA-* tag to the ActiveCampaign contact (best effort, never fails the step).

    SA-Registered (intake) also applies the base tags + ``src:<source>`` and the list. A tag
    with a lifecycle event (domain/marketing.py) also applies ``evt:<event>``, refreshes the
    B2B contact fields and sends the custom event."""
    lead_row = target.lead_row or {}
    tags = [tag]
    intake = tag == Tag.REGISTERED.value
    segment = _segment(settings, lead_row) if intake else None
    if intake:
        source = lead_row.get("source")
        tags = [
            *parse_ac_tags(settings.activecampaign_b2b_base_tags),
            *([f"form:{FORM_TAG.get(source, source)}"] if source else []),
            *(segment.tags() if segment else []),
            tag,
        ]
    synced = await _sync_activecampaign(
        settings, target, tags=tags, event=EVENT_FOR_TAG.get(tag), subscribe=intake, segment=segment
    )
    if segment is not None and segment.invite_email:
        await _sync_invitee(settings, target, segment, MarketingEvent.DM_INVITED)
    elif tag == Tag.BOOKED.value:
        booked_segment = _segment(settings, lead_row)
        if booked_segment is not None and booked_segment.invite_email:
            await _sync_invitee(settings, target, booked_segment, MarketingEvent.DM_MEETING_BOOKED)
    return synced


# crm.leads.source -> the form:<name> tag (docs/segmntations.md A01 triggers on form:booking).
FORM_TAG = {"booking_form": "booking", "direct_form": "direct", "fallback": "booking_fallback", "bitrix": "bitrix"}


def _meeting_text(target: "_Target", settings: Settings) -> str | None:
    """The booked meeting (Riyadh time) for the B2B_MEETING_AT field; None when unknown."""
    key = CustomField.MEETING_AT if target.entity == "lead" else CustomField.DEAL_MEETING_AT
    meeting = _parse_crm_datetime(custom_value(target.record, key))
    return _riyadh(meeting) if meeting else None


async def _sync_invitee(settings: Settings, target: "_Target", segment: LeadSegment, event: MarketingEvent) -> None:
    """A05 / S10: the decision maker the lead invited gets their own ActiveCampaign contact (tag
    invite:dm), named after the inviter, so an AC automation can send one personal invitation.
    No CRM lead and no sales journey for them. Best effort."""
    email = segment.invite_email
    if not email or not _test_recipient_allowed(settings, email):
        return
    lead_row = target.lead_row or {}
    fields = {
        "B2B_COMPANY": (target.company or lead_row.get("company") or "")[:255],
        "B2B_INVITED_BY": (lead_row.get("full_name") or target.customer_name or "")[:255],
        "B2B_SOURCE": "invite",
    }
    meeting = _meeting_text(target, settings) if event == MarketingEvent.DM_MEETING_BOOKED else None
    if meeting:
        fields["B2B_MEETING_AT"] = meeting
    try:
        await sync_b2b_contact(
            settings,
            email=email,
            tags=[*parse_ac_tags(settings.activecampaign_b2b_base_tags), "invite:dm", event_tag(event)],
            subscribe=True,
            fields={k: v for k, v in fields.items() if v},
            event=event.value,
            event_data=event_data(company=fields["B2B_COMPANY"], invited_by=fields["B2B_INVITED_BY"], meeting=meeting),
        )
    except (ActiveCampaignError, ActiveCampaignNotConfigured) as exc:
        logger.warning("crm_invitee_activecampaign_failed", extra={"error": str(exc)[:200]})


async def _sync_activecampaign(
    settings: Settings,
    target: "_Target",
    *,
    tags: list[str],
    event: MarketingEvent | None,
    subscribe: bool = False,
    segment: LeadSegment | None = None,
) -> bool:
    lead_row = target.lead_row or {}
    record = target.record
    deal_value = (
        str(record.amount) if target.entity == "deal" and record is not None and record.amount is not None else None
    )
    loss_reason = (
        custom_text(record, CustomField.LOSS_REASON)
        if event == MarketingEvent.DEAL_LOST and target.entity == "deal"
        else None
    )
    fields: dict[str, str] = {}
    data = ""
    if event is not None:
        stage_tag = STAGE_TAG_FOR_EVENT.get(event)
        tags = [*tags, *([stage_tag] if stage_tag and stage_tag not in tags else []), event_tag(event)]
        owner = None
        try:
            owner = _user_name(await _user(target.assigned_user_id))
        except Exception:  # noqa: BLE001 - the owner name is a nice-to-have
            owner = None
        fields = contact_fields(
            lead_row=lead_row,
            company=target.company,
            stage=event,
            owner=owner,
            deal_value=deal_value,
            loss_reason=loss_reason,
            meeting_at=_meeting_text(target, settings) if event == MarketingEvent.DEMO_REQUESTED else None,
        )
        if segment is not None:
            fields = {**segment.fields(), **fields}
            # Leads born in the CRM carry no first-touch channel of their own: keep the form's.
            if lead_row.get("source") == "bitrix" and not segment.utm:
                fields.pop("B2B_CHANNEL", None)
        data = event_data(
            company=target.company,
            source=lead_row.get("source"),
            deal_id=target.bitrix_id if target.entity == "deal" else lead_row.get("bitrix_deal_id"),
            lead_id=target.bitrix_id if target.entity == "lead" else lead_row.get("bitrix_lead_id"),
            value=fields.get("B2B_DEAL_VALUE"),
            currency=(record.currency if record else None) if deal_value else None,
            owner=owner,
            reason=loss_reason,
            segment=",".join(segment.segments) if segment else None,
            channel=segment.channel if segment else None,
        )
    try:
        await sync_b2b_contact(
            settings,
            email=target.customer_email,
            full_name=lead_row.get("full_name") or target.customer_name,
            phone=normalize_phone(target.customer_phone),
            tags=tags,
            subscribe=subscribe,
            fields=fields or None,
            event=event.value if event else None,
            event_data=data,
        )
        return True
    except (ActiveCampaignError, ActiveCampaignNotConfigured) as exc:
        logger.warning(
            "crm_tag_activecampaign_failed",
            extra={"tags": ",".join(tags)[:200], "error": str(exc)[:200]},
        )
        return False


async def _marketing_event(target: "_Target", settings: Settings, params: dict[str, Any]) -> str:
    """A lifecycle event without an SA-* tag (deal_lost): ActiveCampaign only, best effort."""
    event = MarketingEvent(params["event"])
    if not settings.activecampaign_b2b_enabled:
        raise _Skip("activecampaign_disabled")
    if not target.customer_email:
        raise _Skip("no_customer_email")
    if not _test_recipient_allowed(settings, target.customer_email):
        raise _Skip("not_in_test_recipients")
    if not await _sync_activecampaign(settings, target, tags=[], event=event):
        raise _Skip("activecampaign_failed")
    return f"activecampaign:{event.value}"


async def _campaign_email(settings: Settings, params: dict[str, Any]) -> str:
    """One webinar invitation (row 20) to a tagged customer."""
    email_to = params.get("email")
    if not email_to:
        raise _Skip("no_customer_email")
    if not _test_recipient_allowed(settings, email_to):
        raise _Skip("not_in_test_recipients")
    if await _unsubscribed(email_to):
        raise _Skip("unsubscribed")
    key = params.get("template") or "webinar_invite"
    unsubscribe = _unsubscribe_url(settings, key, email_to)
    if _is_production(settings) and not unsubscribe:
        raise _Skip("unsubscribe_link_unavailable (set CRM_UNSUBSCRIBE_SECRET)")
    ctx = SalesEmailContext(
        recipient_name=str(params.get("name") or "").split()[0] if params.get("name") else "عميلنا العزيز",
        company=params.get("company"),
        booking_url=_tracked(settings.crm_booking_url, "email", params.get("template") or "webinar_invite"),
        extra={"webinar": params.get("webinar") or {}},
        videos=video_links(settings),
        unsubscribe_url=unsubscribe,
    )
    if (settings.crm_email_provider or "sendpulse").lower() == "sendpulse":
        try:
            return await _send_via_sendpulse(settings, email_to, key, ctx)
        except _ProviderUnavailable as exc:
            return f"resend:{await _send_email(settings, email_to, key, ctx)} (fallback: {exc})"
    return f"resend:{await _send_email(settings, email_to, key, ctx)}"


async def _perform(cmd: dict[str, Any], settings: Settings) -> str | None:
    action = cmd["action"]
    entity = cmd["entity"]
    bitrix_id = int(cmd["bitrix_id"])
    params = cmd.get("params") or {}
    if action == "campaign_email":
        return await _campaign_email(settings, params)
    if action == "marketing_email":
        return await _marketing_email(settings, params)
    if action == "marketing_signal":
        return await _marketing_signal(settings, params)
    if (
        action == "email"
        and params.get("template") in MARKETING_EMAILS
        and marketing_owned_by_activecampaign(settings.crm_marketing_emails)
    ):
        # ActiveCampaign sends its own version of this marketing email (domain/marketing.py).
        raise _Skip("activecampaign_owns_marketing")
    crm = _crm()

    subject = ref(entity, bitrix_id)
    if action == "comment":
        return str(await crm.add_note(subject, params["text"]))

    if action == "set_lead_stage":
        target_stage = LeadStage(params["stage"])
        mapping = await _stage_map("lead")
        status_id = next((sid for sid, key in sorted(mapping.items()) if key and key == target_stage.value), None)
        status_id = status_id or DEFAULT_STATUS_FOR.get(target_stage)
        if not status_id:
            raise _Skip(f"no_status_for_{target_stage.value}")
        current = await crm.get(subject)
        current_stage = resolve_lead_stage(
            current.status if current else None, mapping, current.stage_group if current else None
        )
        # Never move a lead the rep has already advanced.
        if current_stage not in (None, LeadStage.NEW):
            raise _Skip(f"already_{current_stage.value}")
        await crm.update(subject, RecordChanges(status=status_id))
        return status_id

    target = await _load_target(entity, bitrix_id, cmd.get("lead_id"))

    if action == "duplicate_check":
        if not crm.capabilities.duplicate_search:
            raise _Skip("provider_has_no_duplicate_search")
        found = await crm.find_duplicates(
            emails=[e for e in [target.customer_email] if e], phones=[p for p in [target.customer_phone] if p]
        )
        others = {
            kind: [i for i in ids if not (kind == EntityKind.LEAD and entity == "lead" and i == str(bitrix_id))]
            for kind, ids in found.items()
        }
        others = {kind: ids for kind, ids in others.items() if ids}
        if not others:
            raise _Skip("no_duplicates")
        links = [
            f"{kind.value.title()} #{item}: {record_link(crm, EntityRef(kind, item))}"
            for kind, ids in others.items()
            for item in ids[:5]
        ]
        text = "⚠️ سجلات مطابقة بالبريد أو الهاتف (Possible duplicates):\n" + "\n".join(links)
        await crm.add_note(subject, text)
        if (
            settings.activecampaign_b2b_enabled
            and target.customer_email
            and _test_recipient_allowed(settings, target.customer_email)
        ):
            try:  # A11: AC automations can exclude or merge flagged contacts
                await sync_b2b_contact(settings, email=target.customer_email, tags=["flag:duplicate"])
            except (ActiveCampaignError, ActiveCampaignNotConfigured) as exc:
                logger.warning("crm_duplicate_flag_failed", extra={"error": str(exc)[:200]})
        await _marketing_tags(settings, target.customer_email, ["flag:duplicate"])
        return ",".join(f"{k.value.upper()}:{len(v)}" for k, v in others.items())

    if action == "tag":
        return await _apply_tag(crm, cmd, target, settings, params)

    if action == "start_sequence":
        return await _start_sequence(target, settings, params, cmd.get("lead_id"))

    if action == "marketing_event":
        return await _marketing_event(target, settings, params)

    if action == "email":
        if not target.customer_email:
            raise _Skip("no_customer_email")
        if not _test_recipient_allowed(settings, target.customer_email):
            raise _Skip("not_in_test_recipients")
        if params["template"] in MARKETING_EMAIL_KEYS:
            if await _unsubscribed(target.customer_email):
                raise _Skip("unsubscribed")
            if _is_production(settings) and not _unsubscribe_url(settings, params["template"], target.customer_email):
                raise _Skip("unsubscribe_link_unavailable (set CRM_UNSUBSCRIBE_SECRET)")
        if params["template"] == "nurture_3":
            content = _nurture3_content(settings)
            if content is None and "nurture" not in video_links(settings):
                raise _Skip("nurture_email3_not_configured")
            if content is not None:
                params = {**params, "content": content}
        ctx = await _email_context(target, settings, params)
        provider = (settings.crm_email_provider or "sendpulse").strip().lower()
        fallback_reason = None
        if provider == "sendpulse":
            try:
                sent = await _send_via_sendpulse(settings, target.customer_email, params["template"], ctx)
            except _ProviderUnavailable as exc:
                fallback_reason = str(exc)
                logger.warning("crm_sendpulse_email_fallback", extra={"entity": entity, "reason": fallback_reason})
            else:
                try:
                    await crm.add_note(
                        subject,
                        f"✉️ أُرسل البريد «{params['template']}» إلى {target.customer_email} عبر SendPulse ({sent}).",
                    )
                except CrmError:
                    logger.warning("crm_email_comment_failed", extra={"entity": entity, "id": bitrix_id})
                return sent
        if settings.crm_email_via_bitrix and provider == "bitrix":
            try:
                activity_id = await _send_from_rep_mailbox(crm, cmd, target, settings, params["template"], ctx)
                return f"{crm.name}-activity:{activity_id}"
            except _RepMailboxUnavailable as exc:
                fallback_reason = str(exc)
                logger.warning(
                    "crm_rep_mailbox_fallback",
                    extra={"entity": entity, "bitrix_id": bitrix_id, "reason": fallback_reason[:200]},
                )
        message_id = await _send_email(settings, target.customer_email, params["template"], ctx)
        note = f" — primary sender unavailable: {fallback_reason}" if fallback_reason else ""
        try:
            await crm.add_note(
                subject,
                f"✉️ أُرسل البريد «{params['template']}» إلى {target.customer_email} من العنوان المركزي (Resend {message_id}){note}",
            )
        except CrmError:
            logger.warning("crm_email_comment_failed", extra={"entity": entity, "id": bitrix_id})
        return f"resend:{message_id}" + (" (fallback)" if fallback_reason else "")

    if action == "internal_email":
        user_id = settings.crm_manager_user_id if params.get("to") == "manager" else target.assigned_user_id
        to_email = _user_email(await _user(user_id))
        if not to_email:
            raise _Skip("no_internal_recipient")
        ctx = await _email_context(target, settings, params)
        return await _send_email(settings, to_email, params["template"], ctx)

    if action == "whatsapp":
        return await _send_whatsapp(crm, target, settings, params)

    if action in ("nurture", "process"):  # "process": journeys started before the SendPulse API
        return await _subscribe_nurture(target, settings)

    if action == "task":
        responsible = settings.crm_manager_user_id if params.get("to") == "manager" else target.assigned_user_id
        responsible = responsible or (_assignees(settings) or [None])[0]
        if not responsible:
            raise _Skip("no_responsible_user")
        title = params["title"].format(company=target.company or "—")
        description = (params.get("description") or "").format(company=target.company or "—")
        if crm.capabilities.tasks:
            try:
                task_id = await crm.add_task(
                    TaskDraft(
                        title=title,
                        description=description + f"\n\n{record_link(crm, subject)}",
                        assignee_id=str(responsible),
                        deadline=datetime.fromisoformat(params["deadline"]),
                        links=(subject,),
                    )
                )
                return str(task_id)
            except CrmCapabilityUnavailable:
                pass
        # No tasks on the reachable endpoint (e.g. a crm-only app proxy): leave the to-do on the
        # CRM timeline instead, where the responsible rep sees it.
        rep = _user_name(await _user(int(responsible))) or f"#{responsible}"
        deadline = _riyadh(datetime.fromisoformat(params["deadline"])) if params.get("deadline") else "—"
        comment_id = await crm.add_note(subject, f"📌 مهمة لـ {rep} (حتى {deadline}): {title}\n{description}")
        return f"comment:{comment_id} (task scope unavailable)"

    raise ApplicationError(f"Unknown CRM action: {action}", type="CrmUnknownAction", non_retryable=True)


@activity.defn
async def crm_step(cmd: dict) -> dict:
    """Run one guarded side effect.

    ``cmd``: workflow_id, step_key, action, entity, bitrix_id, lead_id?, params.
    Returns {"status": succeeded|skipped|already, "ref": ...}.
    """
    settings = _settings()
    workflow_id, step_key, action = cmd["workflow_id"], cmd["step_key"], cmd["action"]
    async with crm_session() as session:
        done = await CrmRepository(session).begin_step(workflow_id, step_key, action)
    if done is not None:
        return {"status": "already", "ref": done.get("provider_reference")}
    try:
        ref = await _perform(cmd, settings)
    except _Skip as skip:
        async with crm_session() as session:
            await CrmRepository(session).finish_step(workflow_id, step_key, status="skipped", detail=str(skip))
        return {"status": "skipped", "ref": None, "detail": str(skip)}
    except CrmNotConfigured as exc:
        raise ApplicationError(str(exc), type="CrmNotConfigured", non_retryable=True) from None
    except Exception as exc:
        async with crm_session() as session:
            await CrmRepository(session).finish_step(workflow_id, step_key, status="failed", error=str(exc)[:1000])
        raise
    async with crm_session() as session:
        await CrmRepository(session).finish_step(workflow_id, step_key, status="succeeded", provider_reference=ref)
    return {"status": "succeeded", "ref": ref}


@activity.defn
async def crm_start_nurture(lead_id: str, bitrix_lead_id: int, time_scale: float, first_delay_seconds: float = 0.0) -> str:
    """Start the lead's NurtureWorkflow (idempotent: one series per lead)."""
    starter = await get_crm_starter(_settings())
    return await starter.start_nurture(lead_id, bitrix_lead_id, time_scale, first_delay_seconds)


# =========================================================================== hesitant-customer sequences


async def _start_sequence(target: "_Target", settings: Settings, params: dict[str, Any], lead_id: str | None) -> str:
    """Start one track-2 sequence (HesitantSequenceWorkflow); idempotent per sequence id."""
    sequence = Sequence(params["sequence"])
    lead_row = target.lead_row or {}
    lead_id = str(lead_row.get("lead_id") or lead_id or "") or None
    bitrix_lead_id = target.bitrix_id if target.entity == "lead" else lead_row.get("bitrix_lead_id")
    deal_id = target.bitrix_id if target.entity == "deal" else lead_row.get("bitrix_deal_id")
    if not lead_id and not deal_id:
        raise _Skip("no_subject")
    spec = {
        "sequence": sequence.value,
        "lead_id": lead_id,
        "bitrix_lead_id": int(bitrix_lead_id) if bitrix_lead_id else None,
        "deal_id": int(deal_id) if deal_id else None,
        "anchor": params.get("anchor") or datetime.now(timezone.utc).isoformat(),
        "time_scale": _journey_config(settings)["time_scale"],
        "ref": params.get("ref"),
    }
    starter = await get_crm_starter(settings)
    return await starter.start_sequence(spec)


def _ksa_day(value: datetime) -> Any:
    return value.astimezone(BusinessCalendar().tz).date()


ALLOWED_NOBOOKING_STAGES = frozenset({LeadStage.NEW, LeadStage.CONTACT_ATTEMPT})
QUOTE_DONE = frozenset({DealStage.NEGOTIATION, DealStage.WON, DealStage.LOST})


async def _gate_reason(cmd: dict[str, Any], settings: Settings, crm: CrmProvider, now: datetime) -> tuple[str | None, str | None]:
    """(stop reason, phone) for one sequence row; None = go on. ``nurture`` gets the generic checks only."""
    sequence = str(cmd["sequence"])
    started = datetime.fromisoformat(cmd["started_at"])
    lead_id = cmd.get("lead_id")
    async with crm_session() as session:
        repo = CrmRepository(session)
        lead_row = await repo.get_lead(lead_id) if lead_id else None
        lead_map = await repo.stage_map("lead")
        deal_map = await repo.stage_map("deal")
    bitrix_lead_id = cmd.get("bitrix_lead_id") or (lead_row or {}).get("bitrix_lead_id")
    deal_id = cmd.get("deal_id") or (lead_row or {}).get("bitrix_deal_id")

    lead = await crm.get(lead_ref(bitrix_lead_id)) if bitrix_lead_id else None
    deal = await crm.get(deal_ref(deal_id)) if deal_id else None
    if bitrix_lead_id and lead is None and not deal:
        return "lead_deleted", None

    email = (lead.email if lead else None) or (lead_row or {}).get("email")
    phone = (lead.phone if lead else None) or (lead_row or {}).get("phone")
    if deal and not (email and phone) and int_id(deal.contact_id):
        contact = await crm.get(EntityRef(EntityKind.CONTACT, str(deal.contact_id)))
        email = email or (contact.email if contact else None)
        phone = phone or (contact.phone if contact else None)

    if await _unsubscribed(email):
        return "unsubscribed", phone
    if any(is_truthy(custom_value(r, CustomField.REPLIED)) for r in (lead, deal) if r is not None):
        return "replied_marked", phone
    normalized = normalize_phone(phone)
    if normalized:
        async with crm_session() as session:
            contact_row = await CrmRepository(session).get_whatsapp_contact(normalized)
        inbound = (contact_row or {}).get("last_inbound_seen_at")
        if inbound is not None:
            inbound = inbound if inbound.tzinfo else inbound.replace(tzinfo=timezone.utc)
            if inbound >= started:
                return "replied_whatsapp", phone

    lead_stage = resolve_lead_stage(lead.status, lead_map, lead.stage_group) if lead else None
    deal_stage = resolve_deal_stage(deal.status, deal_map, deal.stage_group) if deal else None
    meeting = _parse_crm_datetime(custom_value(lead, CustomField.MEETING_AT))

    if sequence == Sequence.NO_BOOKING:
        if meeting is not None:
            return "booked", phone
        if deal is not None:
            return "converted", phone
        # The rep's first calls (New ↔ Call attempts) do not end the sequence; any other move does.
        if lead_stage not in ALLOWED_NOBOOKING_STAGES:
            return f"stage:{lead_stage.value if lead_stage else lead.status if lead else 'none'}", phone
    elif sequence == Sequence.NOSHOW:
        if lead_stage in (LeadStage.CONVERTED, LeadStage.ATTENDED, LeadStage.JUNK, LeadStage.NURTURE):
            return f"stage:{lead_stage.value}", phone
        missed = str((lead.status if lead else None) or "") in _missed_status_ids(settings)
        missed_meeting = datetime.fromisoformat(cmd["ref_meeting"]) if cmd.get("ref_meeting") else None
        if meeting is not None and meeting > now and meeting.replace(second=0, microsecond=0) != missed_meeting:
            return "rebooked", phone
        if not missed:
            return "left_missed", phone
    elif sequence == Sequence.ATTENDED_QUIET:
        if deal_stage in (DealStage.PROPOSAL, *QUOTE_DONE):
            return f"deal:{deal_stage.value}", phone
        if deal is None and lead_stage in (LeadStage.JUNK, LeadStage.NURTURE, LeadStage.MEETING_RESCHEDULE):
            return f"stage:{lead_stage.value}", phone
    elif sequence == Sequence.QUOTE:
        if deal is None:
            return "deal_deleted", phone
        if deal_stage != DealStage.PROPOSAL:
            return f"deal:{deal_stage.value if deal_stage else deal.status}", phone
    return None, phone


@activity.defn
async def crm_sequence_gate(cmd: dict) -> dict:
    """May a hesitant-customer sequence send its next row?

    ``cmd``: sequence, lead_id?, bitrix_lead_id?, deal_id?, ref?, started_at, row, channel, throttled.
    Returns ``{"stop": reason}`` (reply, booking, stage change, unsubscribe…), ``{"wait_until": iso}``
    (this customer already got a WhatsApp today: next day's sending window), or ``{}`` (go).
    """
    settings = _settings()
    if not settings.crm_enabled:
        return {"stop": "crm_disabled"}
    crm = _crm()
    now = datetime.now(timezone.utc)
    ref = cmd.get("ref")
    if cmd.get("sequence") == Sequence.NOSHOW.value and ref and ref != "none":
        cmd = {**cmd, "ref_meeting": ref_to_datetime(ref).isoformat()}
    reason, phone = await _gate_reason(cmd, settings, crm, now)
    if reason:
        logger.info("crm_sequence_stopped", extra={"sequence": cmd.get("sequence"), "row": cmd.get("row"), "reason": reason})
        return {"stop": reason}
    if cmd.get("channel") == "whatsapp" and cmd.get("throttled"):
        normalized = normalize_phone(phone)
        if normalized:
            async with crm_session() as session:
                contact_row = await CrmRepository(session).get_whatsapp_contact(normalized)
            last = (contact_row or {}).get("last_outbound_at")
            if last is not None:
                last = last if last.tzinfo else last.replace(tzinfo=timezone.utc)
                if _ksa_day(last) == _ksa_day(now):
                    calendar = BusinessCalendar()
                    tomorrow = (now.astimezone(calendar.tz) + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                    return {"wait_until": calendar.next_open(tomorrow).isoformat()}
    return {}


@activity.defn
async def crm_campaign_audience(tag: str, exclude: list[str]) -> list[dict]:
    """Customers carrying ``tag`` (minus ``exclude`` tags) with an email: the webinar audience."""
    async with crm_session() as session:
        rows = await CrmRepository(session).tagged(tag, exclude=sorted({*exclude, Tag.UNSUBSCRIBED.value}))
    return [
        {
            "subject_key": row["subject_key"],
            "email": row["email"],
            "name": row.get("full_name"),
            "company": row.get("company"),
        }
        for row in rows
    ]


# =========================================================================== marketing automations
# Backend replacement of the ActiveCampaign automation builder (domain/marketing_automations.py,
# workflows/marketing_workflow.py, application/marketing_automations.py).


async def _marketing_tags(settings: Settings, email: str | None, tags: list[str]) -> None:
    """Mirror tags on the marketing contact (no automation start). Best effort."""
    from app.modules.sales.application.marketing_automations import MarketingAutomations, automations_on

    if not email or not automations_on(settings) or not _test_recipient_allowed(settings, email):
        return
    try:
        async with crm_session() as session:
            await MarketingAutomations(CrmRepository(session), settings).record(email=email, tags=tags)
    except Exception as exc:  # noqa: BLE001 - never fails the journey step
        logger.warning("crm_marketing_tags_failed", extra={"error": str(exc)[:200]})


async def _marketing_hook(settings: Settings, target: "_Target", tag: str, cmd: dict[str, Any]) -> bool:
    """An SA-* milestone: mirror the tags AC gets onto the marketing contact, start the automations
    the lifecycle event routes to (A01), score intent, and route the invited decision maker (A05).
    Best effort: never fails the tag step."""
    from app.modules.sales.application.marketing_automations import MarketingAutomations, automations_on

    email = target.customer_email
    if not email or not automations_on(settings) or not _test_recipient_allowed(settings, email):
        return False
    lead_row = target.lead_row or {}
    lead_id = str(lead_row.get("lead_id") or cmd.get("lead_id") or "") or None
    event = EVENT_FOR_TAG.get(tag)
    intake = tag == Tag.REGISTERED.value
    segment = _segment(settings, lead_row) if tag in (Tag.REGISTERED.value, Tag.BOOKED.value) else None
    tags = [tag]
    if intake:
        source = lead_row.get("source")
        tags += [*([f"form:{FORM_TAG.get(source, source)}"] if source else []), *(segment.tags() if segment else ["stage:lead"])]
    if event is not None:
        stage_tag = STAGE_TAG_FOR_EVENT.get(event)
        tags += [*([stage_tag] if stage_tag else []), event_tag(event)]
    try:
        async with crm_session() as session:
            service = MarketingAutomations(CrmRepository(session), settings)
            await service.record(
                email=email,
                tags=tags,
                event=event.value if event else None,
                full_name=lead_row.get("full_name") or target.customer_name,
                company=target.company,
                lead_id=lead_id,
            )
            if intake and segment is not None:
                await service.signals(
                    email=email, codes=[*segment.behavior, *(["mql"] if segment.mql else [])], detail="intake"
                )
            if event == MarketingEvent.DEMO_REQUESTED:
                await service.signals(email=email, codes=[], daily=["demo_requested"], detail="booked")
            invite = segment.invite_email if segment is not None else None
            invite_event = (
                MarketingEvent.DM_INVITED if intake else MarketingEvent.DM_MEETING_BOOKED
                if tag == Tag.BOOKED.value else None
            )
            if invite and invite_event and _test_recipient_allowed(settings, invite):
                await service.record(
                    email=invite,
                    tags=["invite:dm", event_tag(invite_event)],
                    event=invite_event.value,
                    company=target.company or lead_row.get("company"),
                    fields={
                        "invited_by": lead_row.get("full_name") or target.customer_name,
                        "meeting_at": _meeting_text(target, settings) if invite_event == MarketingEvent.DM_MEETING_BOOKED else None,
                    },
                )
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("crm_marketing_hook_failed", extra={"tag": tag, "error": str(exc)[:200]})
        return False


async def _marketing_email(settings: Settings, params: dict[str, Any]) -> str:
    """One automation email: the first ready template of ``templates`` (variant, then base)."""
    from app.modules.sales.domain.unsubscribe import click_url

    email_to = params.get("email")
    if not email_to:
        raise _Skip("no_customer_email")
    if not _test_recipient_allowed(settings, email_to):
        raise _Skip("not_in_test_recipients")
    if await _unsubscribed(email_to):
        raise _Skip("unsubscribed")
    unsubscribe = build_unsubscribe_url(settings.api_public_base_url, settings.crm_unsubscribe_secret, email_to)
    if _is_production(settings) and not unsubscribe:
        raise _Skip("unsubscribe_link_unavailable (set CRM_UNSUBSCRIBE_SECRET)")
    keys = [str(k) for k in params.get("templates") or []]
    async with crm_session() as session:
        repo = CrmRepository(session)
        template = await repo.ready_template(keys)
        contact = await repo.get_marketing_contact(params["email_key"]) or {}
        lead_row = await repo.get_lead(params["lead_id"]) if params.get("lead_id") else None
    if template is None:
        raise _Skip(f"copy_missing:{keys[-1] if keys else '-'}")
    key = str(template["template_key"])
    fields = contact.get("fields") or {}
    name = (lead_row or {}).get("full_name") or contact.get("full_name") or ""
    booking = with_utm(settings.crm_booking_url, source="crm_automation", medium="email", campaign=key)
    button = template.get("button_url") or booking
    ctx = SalesEmailContext(
        recipient_name=str(name).split()[0] if str(name).split() else "عميلنا العزيز",
        company=(lead_row or {}).get("company") or contact.get("company"),
        booking_url=click_url(settings.api_public_base_url, settings.crm_unsubscribe_secret, params["email_key"], booking, key),
        extra={
            "content": {
                "subject": template["subject"],
                "heading": template.get("heading"),
                "lines": template.get("lines") or [],
                "button_label": template.get("button_label"),
                "button_url": click_url(
                    settings.api_public_base_url, settings.crm_unsubscribe_secret, params["email_key"], button, key
                ),
            },
            "invited_by": fields.get("invited_by"),
            "meeting_at_text": fields.get("meeting_at"),
        },
        videos=video_links(settings),
        unsubscribe_url=unsubscribe,
    )
    ref = None
    if (settings.crm_email_provider or "sendpulse").lower() == "sendpulse":
        try:
            ref = await _send_via_sendpulse(settings, email_to, key, ctx)
        except _ProviderUnavailable as exc:
            ref = f"resend:{await _send_email(settings, email_to, key, ctx)} (fallback: {exc})"
    else:
        ref = f"resend:{await _send_email(settings, email_to, key, ctx)}"
    if params.get("capped", True):
        async with crm_session() as session:
            await CrmRepository(session).mark_marketing_email(params["email_key"], datetime.now(timezone.utc))
    await _marketing_comment(settings, lead_row, f"✉️ أتمتة التسويق «{params.get('automation')}»: أُرسل البريد «{key}» إلى {email_to}.")
    return ref


async def _marketing_comment(settings: Settings, lead_row: dict[str, Any] | None, text: str) -> None:
    """Timeline note for the rep on the lead's deal (else lead). Best effort."""
    if not lead_row:
        return
    entity, bitrix_id = (
        ("deal", lead_row.get("bitrix_deal_id")) if lead_row.get("bitrix_deal_id") else ("lead", lead_row.get("bitrix_lead_id"))
    )
    if not bitrix_id:
        return
    try:
        await _crm().add_note(ref(entity, int(bitrix_id)), text)
    except Exception as exc:  # noqa: BLE001
        logger.warning("crm_marketing_comment_failed", extra={"error": str(exc)[:200]})


async def _marketing_signal(settings: Settings, params: dict[str, Any]) -> str:
    """A rep task from an automation row (A06 pricing_return, A08 onboarding_handover)."""
    from app.modules.sales.application.marketing import SalesSignalService

    email = params.get("email")
    if not email:
        raise _Skip("no_customer_email")
    async with crm_session() as session:
        outcome = await SalesSignalService(CrmRepository(session), settings).handle(
            str(params["signal"]), email, {"automation": params.get("automation"), "row": params.get("row")}
        )
    if outcome in ("unknown_contact", "not_in_bitrix", "duplicate"):
        raise _Skip(outcome)
    if outcome == "failed":
        raise ApplicationError("signal task failed", type="CrmSignalFailed")
    return outcome


async def _lead_closed(lead_row: dict[str, Any] | None, automation: str) -> str | None:
    """The CRM says the lead is junk / the deal is lost (no SA tag for those): stop the automation."""
    if not lead_row:
        return None
    crm = _crm()
    async with crm_session() as session:
        repo = CrmRepository(session)
        lead_map = await repo.stage_map("lead")
        deal_map = await repo.stage_map("deal")
    if lead_row.get("bitrix_deal_id"):
        deal = await crm.get(deal_ref(lead_row["bitrix_deal_id"]))
        stage = resolve_deal_stage(deal.status, deal_map, deal.stage_group) if deal else None
        if deal is None:
            return "deal_deleted"
        if stage == DealStage.LOST:
            return "deal:lost"
        return None
    if lead_row.get("bitrix_lead_id"):
        lead = await crm.get(lead_ref(lead_row["bitrix_lead_id"]))
        if lead is None:
            return "lead_deleted"
        stage = resolve_lead_stage(lead.status, lead_map, lead.stage_group)
        if stage == LeadStage.JUNK:
            return "stage:junk"
    return None


@activity.defn
async def crm_marketing_gate(cmd: dict) -> dict:
    """May a marketing automation run its next row?

    ``cmd``: automation, email, email_key, lead_id?, row, action, capped.
    Returns ``{"stop": reason}``, ``{"wait_until": iso}`` (already got a marketing email today), or
    ``{"tags": [...], "intent": n}`` (go; tags pick the row's variant).
    """
    from app.modules.sales.application.marketing_automations import automations_on
    from app.modules.sales.domain.intent import WINDOW
    from app.modules.sales.domain.marketing_automations import AUTOMATIONS, enabled, stop_reason

    settings = _settings()
    automation = AUTOMATIONS.get(str(cmd["automation"]))
    if automation is None:
        return {"stop": "unknown_automation"}
    if not enabled(automation.key, automations_on(settings), settings.crm_marketing_automations):
        return {"stop": "automation_disabled"}
    email = cmd.get("email")
    if await _unsubscribed(email):
        return {"stop": "unsubscribed"}
    now = datetime.now(timezone.utc)
    async with crm_session() as session:
        repo = CrmRepository(session)
        contact = await repo.get_marketing_contact(cmd["email_key"]) or {}
        intent = await repo.intent_score(cmd["email_key"], now - WINDOW)
        lead_row = await repo.get_lead(cmd["lead_id"]) if cmd.get("lead_id") else None
    tags = contact.get("tags") or []
    reason = stop_reason(automation, tags, intent)
    if reason is None and automation.lead_only and settings.crm_enabled:
        try:
            reason = await _lead_closed(lead_row, automation.key)
        except (CrmNotConfigured, ApplicationError):
            reason = None
    if reason:
        logger.info("crm_marketing_stopped", extra={"automation": automation.key, "row": cmd.get("row"), "reason": reason})
        return {"stop": reason}
    if cmd.get("capped"):
        last = contact.get("last_marketing_email_at")
        if last is not None:
            last = last if last.tzinfo else last.replace(tzinfo=timezone.utc)
            if _ksa_day(last) == _ksa_day(now):
                calendar = BusinessCalendar()
                tomorrow = (now.astimezone(calendar.tz) + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                return {"wait_until": calendar.next_open(tomorrow).isoformat()}
    return {"tags": tags, "intent": intent}


@activity.defn
async def crm_marketing_run(cmd: dict) -> None:
    """Projection of a marketing run for the admin view (crm.marketing_runs)."""
    async with crm_session() as session:
        await CrmRepository(session).upsert_marketing_run(
            cmd["workflow_id"],
            automation=cmd["automation"],
            email_key=cmd["email_key"],
            lead_id=cmd.get("lead_id"),
            status=cmd.get("status") or "running",
            current_step=cmd.get("step"),
            detail=cmd.get("detail"),
        )


@activity.defn
async def crm_start_marketing(cmd: dict) -> str | None:
    """Start the follow-up automation (``then``, e.g. warm → exploring)."""
    from app.modules.sales.application.marketing_automations import MarketingAutomations

    async with crm_session() as session:
        return await MarketingAutomations(CrmRepository(session), _settings()).start(
            str(cmd["automation"]), email=str(cmd["email"]), lead_id=cmd.get("lead_id")
        )


ACTIVITIES = [
    crm_marketing_gate,
    crm_marketing_run,
    crm_start_marketing,
    crm_campaign_audience,
    crm_sequence_gate,
    crm_start_nurture,
    crm_load_lead,
    crm_sync_lead,
    crm_lead_converted,
    crm_finish_execution,
    crm_mark_execution,
    crm_sync_deal,
    crm_step,
]

__all__ = ["ACTIVITIES", "DealStage", "LEAD_TERMINAL"]
