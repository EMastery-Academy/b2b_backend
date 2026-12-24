"""Temporal activities for the CRM journeys. They own every side effect.

Each activity re-reads the CRM (the source of truth for stages, through the neutral
``CrmProvider`` port: no vendor fields here) and every side
effect goes through ``crm.workflow_steps``: a step that already succeeded for this
workflow id is never repeated, so retries, replays and new runs of the same
journey cannot send an email, a WhatsApp message or a task twice.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from temporalio import activity
from temporalio.exceptions import ApplicationError

from app.core.config import Settings, get_settings
from app.core.email_address import clean_email, email_issue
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
)
from app.modules.sales.domain.automation_matrix import MARKETING_EMAIL_KEYS, Sequence, Tag, ref_to_datetime
from app.modules.sales.domain.journey_flows import fill_text
from app.modules.sales.domain.no_answer import rules_from as no_answer_rules
from app.modules.sales.domain.policies import BusinessCalendar
from app.modules.sales.application.lead_sync import DELETED, publish_stage_changed, sync_lead_row
from app.modules.sales.domain.whatsapp_catalog import (
    NURTURE_TAG,
    SENDPULSE_TAG,
    TemplateNotUsable,
    WhatsAppTemplate,
    build_components,
    parse_custom,
    parse_overrides,
)
from app.modules.marketing.public import (
    MARKETING_EMAILS,
    LeadSegment,
    last_marketing_email_at,
    lead_segment,
    mark_marketing_email,
    marketing_owned_by_activecampaign,
    with_utm,
)
from app.modules.marketing.public import unsubscribe_url as build_unsubscribe_url
from app.modules.messaging.application import b2b_email
from app.platform import events as platform_events
from app.modules.sales.application.journey_flows import live_journey
from app.modules.sales.application.whatsapp_editor import candidates as whatsapp_candidates
from app.modules.sales.domain.whatsapp_catalog import resolve as resolve_whatsapp
from app.modules.sales.infrastructure.whatsapp_versions import WhatsAppVersionRepository
from app.modules.sales.infrastructure.whatsapp_versions import deleted_templates as deleted_whatsapp_templates
from app.core.errors import IntegrationUnavailableError
from app.modules.integrations.application.ports import CrmProvider
from app.modules.integrations.domain.errors import (
    CrmCapabilityUnavailable,
    CrmError,
    CrmNotConfigured,
    CrmRecordNotFound,
)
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
    parse_crm_datetime as _parse_crm_datetime,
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
from app.modules.messaging.infrastructure.b2b_emails import (
    SalesEmailContext,
    arabic_date,
    reply_mailto,
    arabic_time,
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


def _whatsapp_custom(settings: Settings) -> dict[str, WhatsAppTemplate]:
    return parse_custom(getattr(settings, "crm_whatsapp_custom_templates", "{}"))


async def _whatsapp_versions(key: str) -> list[dict[str, Any]]:
    """Staff's saved texts. Unreadable = the built-in text: a message is better than none."""
    try:
        async with crm_session() as session:
            return await WhatsAppVersionRepository(session).list(key)
    except Exception:  # noqa: BLE001
        logger.exception("crm_whatsapp_versions_unreadable", extra={"message_key": key})
        return []


async def _whatsapp_live(client: Any) -> dict[tuple[str, str], dict[str, Any]]:
    """The bot's templates (cached) without the ones staff deleted since the cache was filled."""
    templates = await client.templates_by_key()
    deleted = await deleted_whatsapp_templates()
    return {key: value for key, value in templates.items() if key not in deleted}


_is_production = b2b_email.is_production
_digits = b2b_email.digits
_test_recipient_allowed = b2b_email.recipient_allowed  # outside production: CRM_TEST_RECIPIENTS only


def _crm_url(entity: str, entity_id: int | str) -> str:
    return record_link(_crm(), ref(entity, entity_id))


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
                            assessment=json.loads(row.get("payload_json") or "{}").get("assessment"),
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
        try:
            record = await crm.get(lead_ref(bitrix_id))
        except CrmRecordNotFound:
            record = None
        if record is None:
            # Deleted in the CRM (test leads, merges; the adapter answers None for "Not found"): end
            # the journey for good. Carrying on with no record would start sequences for nobody.
            await repo.update_lead(lead_id, status="failed")
            raise ApplicationError(
                f"CRM lead {bitrix_id} was deleted in the CRM", type="CrmLeadNotFound", non_retryable=True
            )
        status_id = record.status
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
        # Read once per run: journeys started before this key existed keep their old path.
        "journey_flows": bool(settings.crm_matrix_only and settings.crm_journey_flows_enabled),
    }


@activity.defn
async def crm_sync_lead(lead_id: str) -> dict:
    """Current stage from the CRM; also copies the rep's edits onto the lead row (lead_sync.py).

    ``no_answer`` (only when the lead sits in a No Answer status): the ladder step the journey runs
    next (domain/no_answer.py). Absent otherwise, so older journeys replay unchanged."""
    settings = _settings()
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
        await sync_lead_row(repo, row, record)
        await repo.upsert_execution(
            lead_workflow_id(lead_id),
            kind="lead",
            stage=stage.value if stage else None,
            bitrix_stage_id=status_id,
        )
    meeting_at = _parse_crm_datetime(custom_value(record, CustomField.MEETING_AT))
    snapshot = {
        "stage": stage.value if stage else None,
        "status_id": status_id,
        "meeting_at": meeting_at.isoformat() if meeting_at else None,
        "missed": str(status_id or "") in _missed_status_ids(settings),
    }
    ladder = no_answer_rules(settings).snapshot(status_id) if record is not None else None
    if ladder is not None:
        snapshot["no_answer"] = ladder
    return snapshot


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
            lead_id = workflow_id.removeprefix("crm-lead-")
            row = await repo.get_lead(lead_id)
            if row is not None and row["status"] != DELETED:  # a deleted lead stays deleted
                await repo.update_lead(lead_id, status="completed")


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
            before = await repo.get_execution(deal_workflow_id(bitrix_deal_id))
            await repo.upsert_execution(
                deal_workflow_id(bitrix_deal_id),
                kind="deal",
                lead_id=str(lead_row["lead_id"]) if lead_row else None,
                bitrix_entity_id=int(bitrix_deal_id),
                bitrix_stage_id=record.status,
            )
            previous = (before or {}).get("bitrix_stage_id")
            if record.status and record.status != previous:
                await publish_stage_changed(lead_row, entity="deal", bitrix_id=int(bitrix_deal_id),
                                            status=str(record.status), previous=previous)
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
    customer_email: str | None  # cleaned (clean_email); None when missing or unusable
    customer_phone: str | None
    customer_name: str
    company: str | None
    assigned_user_id: int | None
    email_issue: str | None = None  # no_customer_email | invalid_customer_email
    scheduled_link: str | None = None  # Meet link of the meeting staff scheduled (crm.meetings)

    def no_email(self) -> "_Skip":
        return _Skip(self.email_issue or "no_customer_email")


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
    scheduled_link = await _scheduled_link(entity, bitrix_id, lead_row)
    first_name = str(name).split()[0] if str(name).split() else "بك"
    issue = email_issue(email)
    if issue == "invalid_customer_email":
        logger.warning("crm_customer_email_invalid", extra={"entity": entity, "id": bitrix_id})
    return _Target(
        entity=entity,
        bitrix_id=bitrix_id,
        record=record,
        lead_row=lead_row,
        customer_email=clean_email(email),
        email_issue=issue,
        customer_phone=phone,
        customer_name=first_name,
        company=company,
        assigned_user_id=int_id(record.assignee_id) if record else None,
        scheduled_link=scheduled_link,
    )


async def _scheduled_link(entity: str, bitrix_id: int, lead_row: dict[str, Any] | None) -> str | None:
    from app.modules.sales.infrastructure.meeting_repository import MeetingRepository

    try:
        async with crm_session() as session:
            meetings = MeetingRepository(session)
            row = await meetings.active(entity, bitrix_id)
            if row is None and entity == "deal" and (lead_row or {}).get("bitrix_lead_id"):
                row = await meetings.active("lead", int(lead_row["bitrix_lead_id"]))
    except Exception:  # noqa: BLE001 - the CRM field stays the main source; a lookup never stops a message
        logger.warning("crm_scheduled_link_lookup_failed", extra={"entity": entity, "id": bitrix_id})
        return None
    return row["meet_link"] if row else None


async def _ensure_meeting(crm: CrmProvider, target: "_Target", settings: Settings, params: dict[str, Any]) -> str:
    """Before a confirmation: the host's calendar holds the meeting and the CRM holds its link. Without
    a connected host the journey goes on with the CRM_REP_MEETING_LINKS / default room, as before."""
    from app.modules.integrations.infrastructure.registry import get_meeting_calendar
    from app.modules.sales.application.meetings import MeetingError, MeetingService
    from app.modules.sales.infrastructure.meeting_repository import MeetingRepository
    from app.modules.sales.infrastructure.temporal import LazyCrmStarter

    if target.record is None:
        raise _Skip("record_deleted")
    try:
        calendar = get_meeting_calendar(settings)
    except IntegrationUnavailableError as exc:
        raise _Skip(f"google_meet_unavailable: {exc}") from None
    async with crm_session() as session:
        service = MeetingService(MeetingRepository(session), CrmRepository(session), crm, calendar,
                                 LazyCrmStarter(settings), settings)
        try:
            outcome, meeting_id = await service.ensure_for_record(
                target.record, datetime.fromisoformat(params["meeting_at"]), entity=target.entity,
                lead_row=target.lead_row)
        except MeetingError as exc:
            if exc.code == "calendar_error":
                raise  # a hiccup: the activity retries
            if exc.code in ("host_not_connected", "reconnect_needed") and _meeting_link(target, settings) is None:
                await crm.add_note(
                    ref(target.entity, target.bitrix_id),
                    "📌 لم يُنشأ رابط Google Meet لهذا الموعد لأن حساب Google للمضيف غير مربوط. اربط الحساب من "
                    "لوحة المبيعات (الربط مع الأنظمة) أو أضف رابط الاجتماع يدويًا في حقل الرابط.")
            raise _Skip(f"{exc.code}: {exc}") from None
    return f"{outcome}:{meeting_id}" if meeting_id else outcome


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
        reply_url=_reply_url(settings, _user_email(rep)),
        links={k: _tracked(v, "email", extra.get("template"), k) or v for k, v in _content_links(settings).items()},
        crm_url=_crm_url(target.entity, target.bitrix_id),
        source=row.get("source"),
        utm_campaign=row.get("utm_campaign"),
        extra={**extra, "segment_rows": (seg.brief() if (seg := _segment(settings, row)) else []), "first_contact_hours": seg.first_contact_hours if seg and seg.heat else None, "contact_name": (target.record.full_name if target.record else "") or row.get("full_name")},
        videos=video_links(settings),
        unsubscribe_url=_unsubscribe_url(settings, extra.get("template"), target.customer_email),
    )


video_links = b2b_email.video_links


def _unsubscribe_url(settings: Settings, template: str | None, email: str | None) -> str | None:
    # Matrix marketing emails, and marketing-copy emails (mkt_*) sent by segment campaigns.
    if template not in MARKETING_EMAIL_KEYS and not (template or "").startswith("mkt_"):
        return None
    return build_unsubscribe_url(settings.api_public_base_url, settings.crm_unsubscribe_secret, email)


# Deal emails that link the personalized company page (application/company_pages.py).
PAGE_EMAILS = frozenset({"proposal_sent", "deal_won"})


async def _company_page_links(settings: Settings, bitrix_deal_id: int, template: str) -> dict[str, Any]:
    """proposal_url / onboarding_url (+ the offer's quote for the email chart). The page is made
    here when the deal webhook did not create it yet. Best effort: the email goes out without it."""
    from app.modules.sales.application.company_pages import OFFER, ONBOARDING, CompanyPageService, pages_on

    if not pages_on(settings):
        return {}
    try:
        async with crm_session() as session:
            service = CompanyPageService(CrmRepository(session), _crm(), settings)
            links = await service.links_for_deal(bitrix_deal_id)
            wanted = OFFER if template == "proposal_sent" else ONBOARDING
            key = "proposal_url" if wanted == OFFER else "onboarding_url"
            if key not in links:
                await service.ensure_for_deal(bitrix_deal_id, wanted, created_by="email")
                links = await service.links_for_deal(bitrix_deal_id)
            return links
    except Exception:  # noqa: BLE001
        logger.warning("crm_company_page_links_failed", extra={"deal_id": bitrix_deal_id})
        return {}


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
    """The record's own link; else the rep's meeting room (CRM_REP_MEETING_LINKS); else the team
    room (CRM_DEFAULT_MEETING_LINK). Without any, meeting WhatsApps skip and the rep gets a note."""
    link = custom_text(target.record, CustomField.MEETING_LINK)
    if link and link.startswith(("http://", "https://")):
        return link
    if target.scheduled_link:  # the portal may have no link field on deals
        return target.scheduled_link
    rooms = rep_meeting_links(settings.crm_rep_meeting_links)
    fallback = rooms.get(str(target.assigned_user_id)) if target.assigned_user_id else None
    fallback = fallback or (settings.crm_default_meeting_link or "").strip()
    return fallback if fallback.startswith("https://") else None


def rep_meeting_links(raw: str | None) -> dict[str, str]:
    """CRM_REP_MEETING_LINKS JSON -> {user id: https link}; anything else is dropped."""
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k).strip(): str(v).strip() for k, v in data.items()
            if isinstance(v, str) and v.strip().startswith("https://")}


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


def _reply_url(settings: Settings, rep_email: str | None = None) -> str | None:
    """"Send us a suitable time": a reply to whoever receives this email's replies."""
    return reply_mailto(settings.crm_email_reply_to or clean_email(rep_email) or settings.crm_email_contact)


def _content_links(settings: Settings) -> dict[str, str]:
    try:
        raw = json.loads(settings.crm_content_links or "{}")
    except ValueError:
        logger.warning("crm_content_links_invalid_json")
        return {}
    return {str(k): str(v) for k, v in raw.items() if str(v).startswith(("http://", "https://"))}


async def _send_email(settings: Settings, to_email: str, key: str, ctx: SalesEmailContext) -> str:
    """The central Resend sender (messaging). Returns the provider message id."""
    try:
        return await b2b_email.send_via_resend(settings, to_email, key, ctx)
    except b2b_email.EmailSkipped as exc:
        raise _Skip(str(exc)) from None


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
    email = await b2b_email.build(settings, key, to_email=target.customer_email, ctx=ctx)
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
    if key == "meeting_confirmed":  # deals and moved meetings: the same full details as the lead card
        return "meeting_moved" if params.get("moved") else "sa_booked_card"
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
        "meeting_at": _riyadh(meeting),
        "meeting_date": arabic_date(meeting.astimezone(BusinessCalendar().tz)) if meeting else None,
        "meeting_when": params.get("when") or "قريبًا",
        # No link = the template is skipped (never a placeholder in place of a link); see _send_whatsapp.
        "meeting_link": _meeting_link(target, settings),
        "meeting_time": meeting.astimezone(BusinessCalendar().tz).strftime("%H:%M") if meeting else None,
        "header_image_url": settings.crm_whatsapp_booked_image_url,
    }
    for name, url in _content_links(settings).items():
        values[f"link:{name}"] = url
    return values


WHATSAPP_CONFIRM_DELAY_SECONDS = 3.0
_OUTBOUND = 2  # SendPulse message direction: 2 = from the bot


def outbound_since(messages: list[Any], started: datetime, template: str) -> dict[str, Any] | None:
    """The bot message sent at or after ``started`` (10 s clock margin), for this template if it says."""
    from app.modules.sales.application.whatsapp import parse_time

    floor = started - timedelta(seconds=10)
    for message in messages:
        if not isinstance(message, dict) or message.get("direction") != _OUTBOUND:
            continue
        at = parse_time(message.get("created_at"))
        if at is None or at < floor:
            continue
        data = message.get("data") if isinstance(message.get("data"), dict) else {}
        sent = data.get("template") if isinstance(data.get("template"), dict) else {}
        if sent.get("name") and sent.get("name") != template:
            continue
        return message
    return None


async def _confirm_or_resend(
    client: Any, phone: str, entry: WhatsAppTemplate, components: Any, started: datetime, error: Exception
) -> dict[str, Any]:
    """After a send timeout: if SendPulse shows the message, use it; if it shows none, send once more."""
    await asyncio.sleep(WHATSAPP_CONFIRM_DELAY_SECONDS)
    try:
        contact = await client.contact_by_phone(phone)
        recent = await client.messages(str(contact["id"]), size=5) if contact else []
    except SendPulseError as exc:
        # Cannot tell whether it went out: stop rather than risk a second message.
        raise ApplicationError(
            f"WhatsApp send timed out and could not be confirmed: {error}; check failed: {exc}",
            type="CrmWhatsAppFailed",
            non_retryable=True,
        ) from None
    found = outbound_since(recent, started, entry.name)
    if found is not None:
        logger.info("crm_whatsapp_timeout_confirmed_sent", extra={"template": entry.name})
        return {**found, "contact_id": found.get("contact_id") or (contact or {}).get("id")}
    logger.warning("crm_whatsapp_timeout_resend", extra={"template": entry.name})
    try:
        return await client.send_template(phone=phone, name=entry.name, language=entry.language, components=components)
    except SendPulseError as exc:
        raise ApplicationError(
            f"WhatsApp not sent (after one resend): {exc}", type="CrmWhatsAppFailed", non_retryable=True
        ) from None


async def _send_whatsapp(crm: CrmProvider, target: "_Target", settings: Settings, params: dict[str, Any]) -> str:
    """Send one approved template through the SendPulse API (no retry: never twice)."""
    if not settings.crm_whatsapp_enabled:
        raise _Skip("whatsapp_disabled")
    key = _whatsapp_key(params, target, settings)
    entry: WhatsAppTemplate | None = resolve_whatsapp(key, _whatsapp_overrides(settings), _whatsapp_custom(settings))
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
        templates = await _whatsapp_live(client)
    except SendPulseError as exc:
        # Reading templates failed (nothing was sent): the activity retries.
        raise ApplicationError(f"SendPulse templates unavailable: {exc}", type="CrmWhatsAppUnavailable") from None
    # The newest text Meta approved: staff's versions, then the built-in one, then the template it replaces.
    reasons: list[str] = []
    components = None
    current: WhatsAppTemplate | None = entry
    while current is not None and components is None:
        for candidate in whatsapp_candidates(current, await _whatsapp_versions(current.key)):
            try:
                components = build_components(candidate, templates.get((candidate.name, candidate.language)), values)
                entry = candidate
                break
            except TemplateNotUsable as exc:
                reasons.append(str(exc))
        current = (resolve_whatsapp(current.fallback, _whatsapp_overrides(settings), _whatsapp_custom(settings))
                   if current.fallback else None)
    if components is None:
        if any("missing_value:meeting_link" in reason for reason in reasons):
            await _ask_for_meeting_link(crm, target, settings, key)
        raise _Skip(" | ".join(reasons))
    started = datetime.now(timezone.utc)
    try:
        message = await client.send_template(phone=phone, name=entry.name, language=entry.language, components=components)
    except SendPulseError as exc:
        if exc.code != "NETWORK":
            # SendPulse answered with an error: nothing was sent. Recorded as a failed step.
            raise ApplicationError(f"WhatsApp not sent: {exc}", type="CrmWhatsAppFailed", non_retryable=True) from None
        # A timeout may or may not have delivered it: look before sending again (never twice).
        message = await _confirm_or_resend(client, phone, entry, components, started, exc)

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
    field = settings.crm_deal_meeting_link_field if target.entity == "deal" else None
    field = field or settings.crm_meeting_link_field or "(CRM_MEETING_LINK_FIELD غير مضبوط)"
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
    """Customer email through SendPulse SMTP (messaging; never retried: a timeout may have sent it)."""
    try:
        return await b2b_email.send_via_sendpulse(settings, to_email, key, ctx)
    except b2b_email.ProviderUnavailable as exc:
        raise _ProviderUnavailable(str(exc)) from None
    except b2b_email.EmailSkipped as exc:
        raise _Skip(str(exc)) from None
    except b2b_email.EmailNotSent as exc:
        raise ApplicationError(str(exc), type="CrmEmailFailed", non_retryable=True) from None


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
    if await _publish_milestone(settings, target, cmd, key=f"milestone:{subject_key}:{tag}", tag=tag):
        done.append("marketing")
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


# =========================================================================== marketing (outbox)
# Marketing (ActiveCampaign mirror, backend automations, intent) reacts to ``sales.milestone``
# events; the journeys never call it. The payload is a snapshot: marketing never reads sales tables.

MILESTONE_EVENT = "sales.milestone"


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


def _meeting_text(target: "_Target", settings: Settings) -> str | None:
    """The booked meeting (Riyadh time) for the B2B_MEETING_AT field; None when unknown."""
    key = CustomField.MEETING_AT if target.entity == "lead" else CustomField.DEAL_MEETING_AT
    meeting = _parse_crm_datetime(custom_value(target.record, key))
    return _riyadh(meeting) if meeting else None


async def _milestone_payload(
    settings: Settings, target: "_Target", cmd: dict[str, Any], *, tag: str | None, event: str | None, flags: list[str]
) -> dict[str, Any]:
    lead_row = target.lead_row or {}
    record = target.record
    is_deal = target.entity == "deal"
    owner = None
    if tag or event:
        try:
            owner = _user_name(await _user(target.assigned_user_id))
        except Exception:  # noqa: BLE001 - the owner name is a nice-to-have
            owner = None
    return {
        "tag": tag,
        "event": event,
        "flags": flags,
        "lead_id": str(lead_row.get("lead_id") or cmd.get("lead_id") or "") or None,
        "entity": target.entity,
        "crm_id": target.bitrix_id,
        "crm_lead_id": target.bitrix_id if not is_deal else lead_row.get("bitrix_lead_id"),
        "crm_deal_id": target.bitrix_id if is_deal else lead_row.get("bitrix_deal_id"),
        "email": target.customer_email,
        "phone": normalize_phone(target.customer_phone),
        "customer_name": target.customer_name,
        "company": target.company,
        "owner": owner,
        "deal_value": str(record.amount) if is_deal and record is not None and record.amount is not None else None,
        "currency": record.currency if is_deal and record is not None else None,
        "loss_reason": custom_text(record, CustomField.LOSS_REASON) if is_deal else None,
        "meeting_at": _meeting_text(target, settings),
        "lead": _jsonable(lead_row),
    }


async def _publish_milestone(
    settings: Settings,
    target: "_Target",
    cmd: dict[str, Any],
    *,
    key: str,
    tag: str | None = None,
    event: str | None = None,
    flags: list[str] | None = None,
) -> bool:
    """Queue a ``sales.milestone`` for marketing. Best effort: never fails the journey step."""
    if not target.customer_email:
        return False
    try:
        payload = await _milestone_payload(settings, target, cmd, tag=tag, event=event, flags=list(flags or []))
        return bool(await platform_events.publish_now(platform_events.IntegrationEvent(MILESTONE_EVENT, key, payload)))
    except Exception as exc:  # noqa: BLE001
        logger.warning("crm_milestone_publish_failed", extra={"tag": tag, "event": event, "error": str(exc)[:200]})
        return False


async def _marketing_event(target: "_Target", settings: Settings, params: dict[str, Any], cmd: dict[str, Any]) -> str:
    """A lifecycle event without an SA-* tag (deal_lost): marketing only."""
    event = str(params["event"])
    if not target.customer_email:
        raise target.no_email()
    step = f"{cmd.get('workflow_id') or target.entity + '-' + str(target.bitrix_id)}:{cmd.get('step_key') or event}"
    if not await _publish_milestone(settings, target, cmd, key=f"milestone:{step}", event=event):
        raise _Skip("marketing_not_queued")
    return f"marketing:{event}"


async def _campaign_email(settings: Settings, params: dict[str, Any]) -> str:
    """One campaign email to one address: a webinar invitation (row 20), a segment campaign
    (``EmailCampaignWorkflow``) or a one-off send without a CRM record (``outreach.send_to_lead``)."""
    issue = email_issue(params.get("email"))
    if issue:
        raise _Skip(issue)
    email_to = clean_email(params.get("email"))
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
        reply_url=_reply_url(settings),
        extra={**(params.get("extra") or {}), "webinar": params.get("webinar") or {}},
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
    if (
        action == "email"
        and params.get("template") in MARKETING_EMAILS
        and marketing_owned_by_activecampaign(settings.crm_marketing_emails)
        and not params.get("journey")  # an editable journey says itself what it sends
    ):
        # ActiveCampaign sends its own version of this marketing email (domain/marketing.py).
        raise _Skip("activecampaign_owns_marketing")
    crm = _crm()

    subject = ref(entity, bitrix_id)
    if action == "comment" and not params.get("journey"):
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

    if action == "move_lead_status":
        return await _move_lead_status(crm, subject, settings, params, cmd.get("lead_id"))

    target = await _load_target(entity, bitrix_id, cmd.get("lead_id"))

    if action == "comment":
        return str(await crm.add_note(subject, _journey_text(target, settings, params, "text")))

    if action == "start_journey":
        return await _start_journey(target, settings, params, cmd.get("lead_id"))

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
        # A11: marketing tags the contact flag:duplicate (AC automations can exclude or merge it).
        await _publish_milestone(
            settings, target, cmd, key=f"milestone:duplicate:{target.entity}:{target.bitrix_id}", flags=["flag:duplicate"]
        )
        return ",".join(f"{k.value.upper()}:{len(v)}" for k, v in others.items())

    if action == "tag":
        return await _apply_tag(crm, cmd, target, settings, params)

    if action == "ensure_meeting":
        return await _ensure_meeting(crm, target, settings, params)

    if action == "start_sequence":
        return await _start_sequence(target, settings, params, cmd.get("lead_id"))

    if action == "marketing_event":
        return await _marketing_event(target, settings, params, cmd)

    if action == "email":
        if not target.customer_email:
            raise target.no_email()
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
        if entity == "deal" and params["template"] in PAGE_EMAILS:
            params = {**params, **await _company_page_links(settings, bitrix_id, params["template"])}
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
        if params.get("journey"):
            title = _journey_text(target, settings, params, "title")
            description = _journey_text(target, settings, params, "description")
        else:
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


async def _move_lead_status(crm: CrmProvider, subject: EntityRef, settings: Settings, params: dict[str, Any],
                            lead_id: str | None = None) -> str:
    """No-answer ladder: move the lead to ``params["to"]``, but only while it still sits in
    ``params["expect"]`` and nobody reached the customer meanwhile (domain/no_answer.py)."""
    rules = no_answer_rules(settings)
    if not rules.enabled:
        raise _Skip("no_answer_disabled")
    if params.get("rung"):  # a journey step names the rung; its CRM status is configuration
        rung = str(params["rung"])
        level = {"no_answer_2": 2, "no_answer_3": 3}.get(rung)
        to = rules.nurture_status if rung == "nurture" else rules.statuses[level - 1] if level and len(rules.statuses) >= level else None
        if not to:
            raise _Skip(f"status_not_configured:{rung}")
        label = "متردد / Nurturing" if rung == "nurture" else f"No Answer {level}"
        params = {**params, "to": to, "note": f"📵 لم يرد العميل في المهلة المحددة: نُقل تلقائيًا إلى «{label}»."}
    if str(params["to"]) == str(params["expect"]):
        raise _Skip("already_there")
    current = await crm.get(subject)
    if current is None:
        raise _Skip("lead_deleted")
    if str(current.status or "") != str(params["expect"]):
        raise _Skip(f"status_changed:{current.status}")  # the rep moved it: the rep decides
    if is_truthy(custom_value(current, CustomField.REPLIED)):
        raise _Skip("customer_replied")
    meeting = _parse_crm_datetime(custom_value(current, CustomField.MEETING_AT))
    if meeting is not None and meeting > datetime.now(timezone.utc):
        raise _Skip("meeting_booked")
    await crm.update(subject, RecordChanges(status=str(params["to"])))
    if params.get("note"):
        try:
            await crm.add_note(subject, str(params["note"]))  # the adapter adds the "from mastery backend" footer
        except CrmError:
            logger.warning("crm_no_answer_comment_failed", extra={"id": subject.id})
    if params.get("rung") and lead_id:
        # The lead journey acts on the new status now; the CRM's own webhook may come late.
        await (await get_crm_starter(settings)).wake_lead_journey(lead_id)
    return str(params["to"])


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
    params = cmd.get("params") or {}
    if action == "email" and params.get("journey") == "nurture":
        try:  # one marketing email a day, shared with marketing; the email is out, so never fail here
            async with crm_session() as session:
                row = await CrmRepository(session).get_lead(cmd["lead_id"]) if cmd.get("lead_id") else None
            await mark_marketing_email((row or {}).get("email"))
        except Exception:  # noqa: BLE001
            logger.warning("crm_marketing_email_mark_failed", extra={"workflow_id": workflow_id})
    return {"status": "succeeded", "ref": ref}


@activity.defn
async def crm_start_nurture(lead_id: str, bitrix_lead_id: int, time_scale: float, first_delay_seconds: float = 0.0) -> str:
    """Start the lead's nurture series (idempotent: one per lead): the editable journey, or the fixed
    ``NurtureWorkflow`` when the editable journeys are switched off."""
    settings = _settings()
    if settings.crm_journey_flows_enabled:
        target = await _load_target("lead", int(bitrix_lead_id), lead_id)
        try:
            return await _start_journey(
                target, settings, {"journey": "nurture", "first_delay_seconds": first_delay_seconds}, lead_id)
        except _Skip as skip:
            return f"skipped:{skip}"
    starter = await get_crm_starter(settings)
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


def _journey_text(target: "_Target", settings: Settings, params: dict[str, Any], name: str) -> str:
    meeting = _meeting_from(target, settings, params)
    return fill_text(str(params.get(name) or ""), company=target.company, meeting=_riyadh(meeting))


async def _start_journey(target: "_Target", settings: Settings, params: dict[str, Any], lead_id: str | None) -> str:
    """Start one editable journey with a pinned copy of its live graph; idempotent per workflow id.

    ``params``: journey, anchor?, ref?, meeting_at?, moved?, level?, status?, links?, origin?,
    first_delay_seconds?, replaces? (the run for the previous meeting time, cancelled here).
    """
    key = str(params["journey"])
    starter = await get_crm_starter(settings)
    if params.get("replaces"):
        await starter.cancel_workflow(str(params["replaces"]))
    live = await live_journey(key, settings)
    if not live["enabled"]:
        raise _Skip("journey_off")
    lead_row = target.lead_row or {}
    # The caller's spelling of the lead id first: workflow ids are case-sensitive.
    lead_id = str(lead_id or lead_row.get("lead_id") or "") or None
    bitrix_lead_id = target.bitrix_id if target.entity == "lead" else lead_row.get("bitrix_lead_id")
    deal_id = target.bitrix_id if target.entity == "deal" else lead_row.get("bitrix_deal_id")
    if not lead_id and not deal_id:
        raise _Skip("no_subject")
    config = _journey_config(settings)
    return await starter.start_journey({
        "journey": key,
        "version": live["version"],
        "graph": live["graph"],
        "lead_id": lead_id,
        "bitrix_lead_id": int(bitrix_lead_id) if bitrix_lead_id else None,
        "deal_id": int(deal_id) if deal_id else None,
        "entity": target.entity,
        "anchor": params.get("anchor") or datetime.now(timezone.utc).isoformat(),
        "time_scale": config["time_scale"],
        "meeting_minutes": config["meeting_minutes"],
        **{name: params.get(name) for name in ("ref", "meeting_at", "moved", "level", "status", "links", "origin",
                                               "first_delay_seconds")},
    })


def _ksa_day(value: datetime) -> Any:
    return value.astimezone(BusinessCalendar().tz).date()


ALLOWED_NOBOOKING_STAGES = frozenset({LeadStage.NEW, LeadStage.CONTACT_ATTEMPT, LeadStage.NO_ANSWER})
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
        # Until a customer writes, last_inbound_seen_at is the time of our own first send (the poller's
        # starting point), so only a counted reply is a reply.
        inbound = (contact_row or {}).get("last_inbound_seen_at") if (contact_row or {}).get("replies") else None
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
    elif sequence == "won":
        # Moving on to the Customer Success pipeline (no mapped stage) is expected after a win.
        if deal is None or deal_stage == DealStage.LOST:
            return "deal:lost" if deal else "deal_deleted", phone
    elif sequence == "no_answer":
        if lead is None or str(lead.status or "") != str(cmd.get("status") or ""):
            return "status_changed", phone  # the rep moved it: the rep decides
        if meeting is not None and meeting > now:
            return "booked", phone
    elif sequence == "nurture" and cmd.get("journey"):
        missed = str((lead.status if lead else None) or "") in _missed_status_ids(settings)
        if meeting is not None and meeting > now and not missed:
            return "meeting_booked", phone
        if cmd.get("origin") in ("attended", "quote"):
            # They were met or quoted already: "back in sales" is the deal moving on, not the lead's stage.
            if deal_stage in QUOTE_DONE or (cmd["origin"] == "attended" and deal_stage == DealStage.PROPOSAL):
                return f"deal:{deal_stage.value}", phone
            if deal is None and lead_stage == LeadStage.JUNK:
                return "stage:junk", phone
        elif lead_stage in (LeadStage.CONVERTED, LeadStage.ATTENDED, LeadStage.JUNK):
            return f"stage:{lead_stage.value}", phone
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
                    return {"wait_until": _next_window(now)}
    return {}


async def _moment_reason(cmd: dict[str, Any], settings: Settings, crm: CrmProvider) -> str | None:
    """Stop reason of the steps tied to a moment (reminders of one meeting, the thank-you): is it still true?
    A reply does not stop these: a customer who wrote "see you there" still gets the link."""
    entity = "deal" if cmd.get("entity") == "deal" else "lead"
    record_id = cmd.get("deal_id") if entity == "deal" else cmd.get("bitrix_lead_id")
    record = await crm.get(ref(entity, int(record_id))) if record_id else None
    if record is None:
        return f"{entity}_deleted"
    async with crm_session() as session:
        mapping = await CrmRepository(session).stage_map(entity)
    missed = entity == "lead" and str(record.status or "") in _missed_status_ids(settings)
    stage = (resolve_lead_stage if entity == "lead" else resolve_deal_stage)(record.status, mapping, record.stage_group)
    if cmd["journey"] == "meeting":
        current = _parse_crm_datetime(
            custom_value(record, CustomField.MEETING_AT if entity == "lead" else CustomField.DEAL_MEETING_AT))
        wanted = datetime.fromisoformat(str(cmd["meeting_at"]))
        if current is None or current.replace(second=0, microsecond=0) != wanted.replace(second=0, microsecond=0):
            return "meeting_changed"
        # A new date set while the status still says "missed" or "postponed" is a new booking: only a
        # status entered after this meeting was confirmed retires it.
        if (missed or stage == LeadStage.MEETING_RESCHEDULE) and str(record.status or "") != str(cmd.get("status") or ""):
            return "missed" if missed else "postponed"
        over = (*LEAD_TERMINAL, LeadStage.ATTENDED) if entity == "lead" else None
        if (over and stage in over) or (entity == "deal" and stage != DealStage.MEETING):
            return f"stage:{stage.value if stage else record.status}"
        return None
    if missed or stage in (LeadStage.JUNK, LeadStage.MEETING_RESCHEDULE, DealStage.LOST):
        return "missed" if missed else f"stage:{stage.value}"
    return None


def _next_window(now: datetime) -> str:
    calendar = BusinessCalendar()
    tomorrow = (now.astimezone(calendar.tz) + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return calendar.next_open(tomorrow).isoformat()


@activity.defn
async def crm_journey_gate(cmd: dict) -> dict:
    """May an editable journey run its next step? Same answers as ``crm_sequence_gate``.

    ``cmd``: that activity's fields plus journey, followup (a timed wait has passed), entity, meeting_at,
    status, origin, capped (a nurture email: at most one marketing email a day)."""
    settings = _settings()
    if not settings.crm_enabled:
        return {"stop": "crm_disabled"}
    if not (await live_journey(str(cmd["journey"]), settings))["enabled"]:
        return {"stop": "journey_off"}
    if cmd["journey"] == "meeting" or not cmd.get("followup"):
        reason = await _moment_reason(cmd, settings, _crm())
        return {"stop": reason} if reason else {}
    gate = await crm_sequence_gate(cmd)
    if gate or not cmd.get("capped"):
        return gate
    async with crm_session() as session:
        row = await CrmRepository(session).get_lead(cmd["lead_id"]) if cmd.get("lead_id") else None
    last = await last_marketing_email_at((row or {}).get("email"))
    now = datetime.now(timezone.utc)
    return {"wait_until": _next_window(now)} if last is not None and _ksa_day(last) == _ksa_day(now) else {}


@activity.defn
async def crm_journey_has_tag(cmd: dict) -> bool:
    """Does this customer (lead, else deal) carry the SA-* tag?"""
    subject = f"lead:{cmd['lead_id']}" if cmd.get("lead_id") else f"deal:{cmd.get('deal_id')}"
    async with crm_session() as session:
        return await CrmRepository(session).subject_has_tag(subject, str(cmd["tag"]))


@activity.defn
async def crm_journey_run(cmd: dict) -> None:
    """The run's row for the dashboard (``crm.journey_runs``). Never holds up a customer message."""
    from sqlalchemy.exc import ProgrammingError

    from app.modules.sales.infrastructure.journey_repository import JourneyRepository

    next_run_at = cmd.get("next_run_at")
    try:
        async with crm_session() as session:
            await JourneyRepository(session).record_run(
                cmd["workflow_id"], key=cmd["journey"], version=int(cmd["version"]), lead_id=cmd.get("lead_id"),
                deal_id=cmd.get("deal_id"), status=cmd["status"], node=cmd.get("node"),
                next_run_at=datetime.fromisoformat(next_run_at) if next_run_at else None, detail=cmd.get("detail"))
    except ProgrammingError:  # migration 20270223 not applied yet
        logger.warning("crm_journeys_table_missing")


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


@activity.defn
async def crm_email_campaign_audience(filters: dict) -> list[dict]:
    """A segment campaign's recipients (same filters as the lead list), resolved when the run starts:
    unsubscribed, bounced, excluded-tag and (outside production) non-test addresses are left out."""
    from app.modules.sales.application.outreach import AudienceFilters, EmailOutreachService

    spec = dict(filters)
    async with crm_session() as session:
        plan = await EmailOutreachService(session, _settings()).plan_campaign(
            spec.pop("template"), AudienceFilters.from_json(spec))
    return plan.recipients


ACTIVITIES = [
    crm_campaign_audience,
    crm_email_campaign_audience,
    crm_sequence_gate,
    crm_journey_gate,
    crm_journey_has_tag,
    crm_journey_run,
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
