"""Admin view of the CRM journeys: leads, their step timeline, CRM stage mapping, re-runs.

Gated by the marketing scopes, like the B2B showcase admin.
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.booking_links import BLOCKED_MESSAGE, contains_booking_link
from app.core.config import Settings, get_settings
from app.modules.identity import AdminUser, require_permissions
from app.modules.identity.domain.scopes import SALES_READ as ADMIN_MARKETING_READ, SALES_WRITE as ADMIN_MARKETING_WRITE
from app.modules.sales.application.services import (
    CrmReconciler,
    ensure_deal_stages,
    sync_stage_map,
)
from app.modules.sales.application.whatsapp import message_text
from app.modules.sales.domain.dashboard import FUNNEL_FILTERS, DayRange, lead_facets, segment_matches
from app.modules.sales.domain.models import same_phone
from app.modules.sales.domain.whatsapp_catalog import CATALOG as WHATSAPP_CATALOG
from app.modules.sales.domain.whatsapp_catalog import (
    SENDPULSE_TAG,
    TemplateNotUsable,
    WhatsAppTemplate,
    build_components,
    draft_payload,
    dynamic_url_button,
    parse_links,
    parse_overrides,
    placeholder_count,
)
from app.modules.sales.domain.whatsapp_catalog import parse_custom
from app.modules.sales.domain.whatsapp_catalog import resolve as resolve_whatsapp
from app.modules.sales.domain.whatsapp_review import review as review_template
from app.core.errors import IntegrationUnavailableError, NotFoundError
from app.modules.integrations.domain.errors import CrmError, CrmNotConfigured
from app.modules.integrations.domain.models import CustomField, EntityKind, FieldSpec
from app.modules.integrations.domain.models import StageSpec as CrmStageSpec
from app.modules.integrations.infrastructure.registry import crm_provider_name, get_crm_provider
from app.modules.sales.infrastructure.dashboard_queries import SalesDashboardQueries
from app.modules.sales.infrastructure.database import get_crm_session
from app.modules.sales.infrastructure.repositories import CrmRepository
from app.modules.integrations.infrastructure.sendpulse.client import (
    SendPulseError,
    SendPulseNotConfigured,
    get_sendpulse_client,
    normalize_phone,
)
from app.modules.sales.infrastructure.temporal import LazyCrmStarter, lead_workflow_id
from app.modules.sales.presentation.schemas import (
    CrmExecutionOut,
    CrmLeadDetail,
    CrmLeadOut,
    CrmLeadPage,
    CrmStepOut,
    StageKeyIn,
    StageMapOut,
    WebinarCampaignIn,
    WhatsAppSubmitIn,
    WhatsAppTestIn,
)

logger = logging.getLogger("app.crm.admin")

router = APIRouter(prefix="/admin/crm", tags=["Admin CRM"])

# Lead filters on derived (booking-answer) values scan at most this many newest leads.
DERIVED_FILTER_CAP = 5000

_read = require_permissions(ADMIN_MARKETING_READ, ADMIN_MARKETING_WRITE)
_write = require_permissions(ADMIN_MARKETING_WRITE)


def _crm(settings: Settings):
    try:
        return get_crm_provider(settings)
    except (CrmNotConfigured, IntegrationUnavailableError) as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


@router.get("/leads", response_model=CrmLeadPage)
async def list_leads(
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    stage: Annotated[str | None, Query(max_length=40)] = None,
    q: Annotated[str | None, Query(max_length=120, description="Company, name, email or phone contains; or a Bitrix lead/deal id")] = None,
    source: Annotated[str | None, Query(max_length=40)] = None,
    lead_status: Annotated[str | None, Query(alias="status", max_length=20)] = None,
    bitrix_status: Annotated[str | None, Query(max_length=50, description="Exact CRM lead status id (UC_NOANS2); 'none' = not known yet")] = None,
    utm_source: Annotated[str | None, Query(max_length=200)] = None,
    country_code: Annotated[str | None, Query(min_length=2, max_length=2)] = None,
    assigned_user_id: int | None = None,
    tag: Annotated[str | None, Query(max_length=40, description="Has this SA-* tag")] = None,
    funnel: Annotated[str | None, Query(max_length=20, description="Funnel position (won, quoted, attended, no_show, booked, registered) or flag (nurture, unsubscribed)")] = None,
    segment: Annotated[str | None, Query(pattern=r"^S[0-9]{2}$", description="Booking-answer segment code (S01-S17)")] = None,
    segment_tag: Annotated[str | None, Query(max_length=60, description="Booking-answer tag (time:month, plan:start, sector:retail ...)")] = None,
    created_from: Annotated[date | None, Query(description="First KSA day (inclusive)")] = None,
    created_to: Annotated[date | None, Query(description="Last KSA day (inclusive)")] = None,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
) -> CrmLeadPage:
    if funnel and funnel not in FUNNEL_FILTERS:
        raise HTTPException(status_code=422, detail=f"funnel must be one of {', '.join(FUNNEL_FILTERS)}")
    # The segment is derived from the booking answers, not stored: filter those in Python over
    # the SQL matches (lead volume is small; capped), then page.
    derived = bool(segment or segment_tag)
    rows, total = await SalesDashboardQueries(session).list_leads(
        limit=DERIVED_FILTER_CAP if derived else limit,
        offset=0 if derived else offset,
        funnel=funnel,
        stage=stage,
        q=q,
        source=source,
        status=lead_status,
        bitrix_status=bitrix_status,
        utm_source=utm_source,
        country_code=country_code,
        assigned_user_id=assigned_user_id,
        tag=tag,
        created_from=DayRange(created_from, created_from).start_utc if created_from else None,
        created_to=DayRange(created_to, created_to).end_utc if created_to else None,
    )
    items = [CrmLeadOut(**row) for row in rows]
    if derived:
        items = [
            item for item in items
            if segment_matches(item.segments, item.segment_tags, segment=segment, segment_tag=segment_tag)
        ]
        total = len(items)
        items = items[offset : offset + limit]
    return CrmLeadPage(items=items, total=total, limit=limit, offset=offset)


@router.get("/leads/facets")
async def lead_facets_view(
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
) -> dict:
    """Counts behind the lead list's quick queries: funnel position, side flags, booking-answer
    segments and tags, journey status and stage (all leads, newest first, capped)."""
    queries = SalesDashboardQueries(session)
    rows, total = await queries.list_leads(limit=DERIVED_FILTER_CAP, offset=0)
    leads = [CrmLeadOut(**row).model_dump() for row in rows]
    facets = lead_facets(leads, await queries.lead_sa_tags())
    return {"total": total, "counted": len(leads), **facets}


@router.get("/leads/{lead_id}", response_model=CrmLeadDetail)
async def get_lead(
    lead_id: UUID,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
) -> CrmLeadDetail:
    repo = CrmRepository(session)
    row = await repo.get_lead(lead_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Lead not found")
    executions = await repo.executions_for_lead(str(lead_id), row["bitrix_deal_id"])
    steps = await repo.list_steps([item["workflow_id"] for item in executions] or [lead_workflow_id(str(lead_id))])
    steps = sorted([*steps, *await repo.meeting_notice_steps(str(lead_id)),
                    *await repo.journey_steps(str(lead_id), row["bitrix_deal_id"])], key=lambda item: item["created_at"])
    return CrmLeadDetail(
        lead=CrmLeadOut(**row),
        executions=[CrmExecutionOut(**item) for item in executions],
        steps=[CrmStepOut(**item) for item in steps],
    )


@router.post("/leads/{lead_id}/wake", status_code=status.HTTP_202_ACCEPTED)
async def wake_lead(
    lead_id: UUID,
    _: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, str]:
    """Start the journey if it never started, or make it re-read Bitrix now."""
    repo = CrmRepository(session)
    row = await repo.get_lead(lead_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Lead not found")
    if row["status"] == "deleted":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="The lead was deleted in the CRM")
    from app.modules.sales.application.journey_control import journey_lead_key

    # Never str(lead_id) from the URL: its case can differ from the running journey's id.
    key = await journey_lead_key(repo, row)
    starter = LazyCrmStarter(settings)
    await starter.signal_lead_journey(key)
    if row["status"] == "pending_start":
        await repo.update_lead(lead_id, status="running")
    return {"workflow_id": lead_workflow_id(key)}


@router.get("/leads/{lead_id}/journey")
async def lead_journey(
    lead_id: UUID,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Every automation of the lead (journey, sequences, nurture, deal) with its live state."""
    from app.modules.sales.application.journey_control import JourneyControl

    try:
        return await JourneyControl(CrmRepository(session), LazyCrmStarter(settings)).state(lead_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


class JourneyStopIn(BaseModel):
    workflow_ids: list[str] | None = Field(default=None, description="Default: everything still running")


@router.post("/leads/{lead_id}/journey/stop")
async def stop_lead_journey(
    lead_id: UUID,
    body: JourneyStopIn,
    _: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Stop the lead's automations (cancel signal). Nothing more is sent; the CRM record is untouched."""
    from app.modules.sales.application.journey_control import JourneyControl

    try:
        return await JourneyControl(CrmRepository(session), LazyCrmStarter(settings)).stop(lead_id, body.workflow_ids)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/stages", response_model=list[StageMapOut])
async def list_stages(
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
) -> list[StageMapOut]:
    return [StageMapOut(**row) for row in await CrmRepository(session).list_stage_map()]


@router.post("/stages/sync", response_model=list[StageMapOut])
async def sync_stages(
    _: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> list[StageMapOut]:
    """Pull lead statuses and deal stages from Bitrix; guesses a semantic key for new ones."""
    repo = CrmRepository(session)
    try:
        await sync_stage_map(repo, _crm(settings), sales_category_id=settings.crm_deal_category_id or 0)
    except CrmError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    return [StageMapOut(**row) for row in await repo.list_stage_map()]


@router.put("/stages/{entity_type}/{bitrix_stage_id}", response_model=list[StageMapOut])
async def set_stage_key(
    entity_type: Literal["lead", "deal"],
    bitrix_stage_id: str,
    body: StageKeyIn = Body(...),
    _: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
) -> list[StageMapOut]:
    try:
        key = body.validate_for(entity_type)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    repo = CrmRepository(session)
    if not await repo.set_stage_key(entity_type=entity_type, bitrix_stage_id=bitrix_stage_id, semantic_key=key):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Stage not synced yet")
    return [StageMapOut(**row) for row in await repo.list_stage_map()]


@router.post("/stages/ensure")
async def ensure_stages(
    dry_run: bool = Query(default=True),
    _: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Create the sales-pipeline stages the journeys need (تم الاجتماع, متردد / نيرتشر) when
    missing, then re-sync the stage map and pin their meanings. Safe to repeat: an existing
    stage (same id or name) is reused. Defaults to ``dry_run=true``; needs an admin webhook."""
    category = settings.crm_deal_category_id or 0
    try:
        return await ensure_deal_stages(CrmRepository(session), _crm(settings), category_id=category, dry_run=dry_run)
    except CrmError as exc:
        detail = str(exc)
        if exc.code in {"ACCESS_DENIED", "insufficient_scope", "INVALID_CREDENTIALS"}:
            detail += " — creating stages needs an administrator inbound webhook (scope crm)"
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=detail) from exc


# --------------------------------------------------------------------------- WhatsApp (SendPulse)


def _sendpulse(settings: Settings):
    try:
        return get_sendpulse_client(settings)
    except SendPulseNotConfigured as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


async def _live_templates(client, *, refresh: bool = True) -> tuple[dict, set[tuple[str, str]]]:  # noqa: ANN001
    """(the bot's templates now without the deleted ones, the deleted ones). Meta may list a deleted
    template for a while."""
    from app.modules.sales.infrastructure.whatsapp_versions import deleted_templates

    deleted = await deleted_templates()
    live = await client.templates_by_key(refresh=refresh)
    return {key: value for key, value in live.items() if key not in deleted}, deleted


def _bad_gateway(exc: SendPulseError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc))


def _template_row(entry: WhatsAppTemplate, live: dict | None, *, deleted: bool = False) -> dict:
    body = next((c for c in (live or {}).get("components") or [] if str(c.get("type", "")).upper() == "BODY"), {})
    live_params = placeholder_count(body.get("text")) if live else None
    problems = []
    if deleted:
        problems.append("deleted by staff: write a new text for this message")
    elif live is None:
        problems.append("missing: submit the draft" if entry.draft else "missing on the bot")
    else:
        state = str(live.get("status") or "").upper()
        if state != "APPROVED":
            problems.append(f"status {state}" + (f": {live.get('rejected_reason')}" if live.get("rejected_reason") else ""))
        if live_params != len(entry.body_params):
            problems.append(f"template has {live_params} variables, catalog fills {len(entry.body_params)}")
        if dynamic_url_button(live):
            problems.append("template has a dynamic URL button, which no message fills")
        if contains_booking_link(live.get("components")):
            problems.append(BLOCKED_MESSAGE)
    return {
        "message": entry.key,
        "template": entry.name,
        "language": entry.language,
        "category": entry.category,
        "status": "DELETED" if deleted else (live or {}).get("status"),
        "variables": list(entry.body_params),
        "has_draft": bool(entry.draft),
        "ready": not problems,
        "problems": problems,
    }


@router.get("/whatsapp/status")
async def whatsapp_status(
    _: AdminUser = Depends(_read),
    settings: Settings = Depends(get_settings),
) -> dict:
    """API key works, the bot, plan balance/free conversations, kill switch and test filter."""
    client = _sendpulse(settings)
    try:
        bots = await client.bots()
        account = await client.account()
    except SendPulseError as exc:
        raise _bad_gateway(exc) from exc
    bot = next((b for b in bots if str(b.get("id")) == client.bot_id), None)
    return {
        "enabled": settings.crm_whatsapp_enabled,
        "bot_id": client.bot_id,
        "bot_found": bot is not None,
        "bot_name": (bot or {}).get("name"),
        "bot_status": (bot or {}).get("status"),
        "bot_phone": ((bot or {}).get("channel_data") or {}).get("phone"),
        "account": account,
        "test_recipients_only": settings.environment.lower() not in {"production", "prod"},
        "poll_seconds": settings.crm_whatsapp_poll_seconds,
        "nurture_book_id": settings.crm_sendpulse_nurture_book_id,
    }


@router.get("/whatsapp/templates")
async def whatsapp_templates(
    refresh: bool = Query(default=True),
    _: AdminUser = Depends(_read),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Every journey message with its template, approval status and variable check.
    ``ready=false`` messages are skipped (logged) until fixed."""
    client = _sendpulse(settings)
    try:
        live, deleted = await _live_templates(client, refresh=refresh)
    except SendPulseError as exc:
        raise _bad_gateway(exc) from exc
    overrides = parse_overrides(settings.crm_whatsapp_templates)
    custom = parse_custom(settings.crm_whatsapp_custom_templates)
    rows = []
    used: set[tuple[str, str]] = set()
    for key in [*WHATSAPP_CATALOG, *custom]:
        entry = resolve_whatsapp(key, overrides, custom)
        if entry is None:
            continue
        used.add((entry.name, entry.language))
        row = _template_row(entry, live.get((entry.name, entry.language)), deleted=(entry.name, entry.language) in deleted)
        rows.append({**row, "custom": key in custom})
    other = [
        {"template": name, "language": language, "status": row.get("status"), "category": row.get("category")}
        for (name, language), row in sorted(live.items())
        if (name, language) not in used
    ]
    return {
        "messages": rows,
        "ready": sum(1 for row in rows if row["ready"]),
        "total": len(rows),
        "other_templates_on_bot": other,
    }


@router.post("/whatsapp/templates/submit")
async def submit_whatsapp_templates(
    body: WhatsAppSubmitIn = Body(default_factory=WhatsAppSubmitIn),
    _: AdminUser = Depends(_write),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Send catalog drafts that are not on the bot yet to SendPulse for Meta approval.

    Existing names are never resubmitted. ``dry_run`` (default) returns the payloads only.
    Approval is asynchronous (minutes to 24 h); check ``GET /whatsapp/templates``."""
    client = _sendpulse(settings)
    try:
        live, deleted = await _live_templates(client)
    except SendPulseError as exc:
        raise _bad_gateway(exc) from exc
    custom = parse_custom(settings.crm_whatsapp_custom_templates)
    unknown = [key for key in body.messages if key not in WHATSAPP_CATALOG and key not in custom]
    if unknown:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"Unknown messages: {unknown}")
    overrides = parse_overrides(settings.crm_whatsapp_templates)
    results = []
    for key in body.messages or [*WHATSAPP_CATALOG, *custom]:
        entry = resolve_whatsapp(key, overrides, custom)
        if entry is None or not entry.draft:
            continue
        if (entry.name, entry.language) in deleted:
            results.append({"message": key, "template": entry.name, "action": "deleted"})
            continue
        if (entry.name, entry.language) in live:
            results.append({"message": key, "template": entry.name, "action": "exists", "status": live[(entry.name, entry.language)].get("status")})
            continue
        try:
            payload = draft_payload(entry)
        except ValueError as exc:
            results.append({"message": key, "template": entry.name, "action": "manual", "detail": str(exc)})
            continue
        problems, warnings = review_template(payload, live)
        if problems:
            results.append({"message": key, "template": entry.name, "action": "refused", "detail": "; ".join(problems)})
            continue
        if body.dry_run:
            results.append({"message": key, "template": entry.name, "action": "would_submit", "payload": payload,
                            "warnings": [item["message"] for item in warnings]})
            continue
        try:
            created = await client.create_template(payload)
        except SendPulseError as exc:
            results.append({"message": key, "template": entry.name, "action": "failed", "error": str(exc)})
            continue
        results.append({"message": key, "template": entry.name, "action": "submitted", "status": created.get("status"), "id": created.get("id")})
    return {"dry_run": body.dry_run, "results": results}


@router.post("/whatsapp/test")
async def send_whatsapp_test(
    body: WhatsAppTestIn,
    admin: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Send one catalog message with sample values. Only to phones listed in
    CRM_TEST_RECIPIENTS, in every environment."""
    allowed = [item for item in (settings.crm_test_recipients or "").split(",") if item.strip() and "@" not in item]
    if not any(same_phone(item, body.phone) for item in allowed):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Phone is not in CRM_TEST_RECIPIENTS")
    phone = normalize_phone(body.phone)
    entry = resolve_whatsapp(body.message, parse_overrides(settings.crm_whatsapp_templates),
                             parse_custom(settings.crm_whatsapp_custom_templates))
    if entry is None or phone is None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Unknown message or invalid phone")
    client = _sendpulse(settings)
    try:
        live, _ = await _live_templates(client)
    except SendPulseError as exc:
        raise _bad_gateway(exc) from exc
    links = parse_links(settings.crm_content_links)
    sample = {
        "first_name": "تجربة",
        "rep_name": "فريق أكاديمية ماستري",
        "company": "شركة تجريبية",
        "meeting_date": "الخميس 10 ديسمبر 2026",
        "meeting_time": "11:00",
        "meeting_at": "2026-12-10 11:00",
        "meeting_when": "غدًا",
        "meeting_link": "يرسله المستشار قبل الموعد",
        **{f"link:{name}": url for name, url in links.items()},
        **{f"link:{name}": "https://emasteryacademy.com" for name in ("articles", "free_product", "case_study", "offer", "review") if name not in links},
        **body.values,
    }
    from app.modules.sales.application.whatsapp_editor import candidates
    from app.modules.sales.infrastructure.whatsapp_versions import WhatsAppVersionRepository

    components, reasons = None, []
    for candidate in candidates(entry, await WhatsAppVersionRepository(session).list(entry.key)):
        try:
            components, entry = build_components(candidate, live.get((candidate.name, candidate.language)), sample), candidate
            break
        except TemplateNotUsable as exc:
            reasons.append(str(exc))
    if components is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=" | ".join(reasons))
    try:
        message = await client.send_template(phone=phone, name=entry.name, language=entry.language, components=components)
    except SendPulseError as exc:
        raise _bad_gateway(exc) from exc
    contact_id = str(message.get("contact_id") or "") or None
    if contact_id:
        try:
            await client.add_tags(contact_id, [SENDPULSE_TAG])
        except SendPulseError:
            pass
    logger.info("crm_whatsapp_test_sent", extra={"template": entry.name, "admin": getattr(admin, "id", None)})
    return {"sent": True, "template": entry.name, "message_id": message.get("id"), "contact_id": contact_id, "components": components}


@router.get("/whatsapp/contacts/{phone}")
async def whatsapp_contact(
    phone: str,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Support view: the SendPulse contact, our watch row and the last 20 messages."""
    normalized = normalize_phone(phone)
    if normalized is None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid phone")
    client = _sendpulse(settings)
    try:
        contact = await client.contact_by_phone(normalized)
        messages = await client.messages(str(contact["id"]), size=20) if contact else []
    except SendPulseError as exc:
        raise _bad_gateway(exc) from exc
    watch = await CrmRepository(session).get_whatsapp_contact(normalized)
    return {
        "phone": normalized,
        "contact": {k: (contact or {}).get(k) for k in ("id", "name", "tags", "status", "last_activity_at", "is_chat_opened")} if contact else None,
        "watch": watch,
        "messages": [
            {
                "direction": "in" if m.get("direction") == 1 else "out",
                "type": m.get("type"),
                "status": m.get("status"),
                "text": message_text(m),
                "created_at": m.get("created_at"),
            }
            for m in messages
        ],
    }


@router.post("/reconcile")
async def reconcile_now(
    _: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, int]:
    reconciler = CrmReconciler(CrmRepository(session), _crm(settings), LazyCrmStarter(settings), settings)
    return await reconciler.run_once()


@router.post("/leads/sync")
async def sync_leads_from_crm(
    _: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Re-read every open lead from Bitrix now: deleted there → ``deleted`` here (gone from lists and
    counts, journey stopped); edited there → copied here. The reconciler also does this hourly."""
    from app.modules.sales.application.services import sweep_leads

    return await sweep_leads(CrmRepository(session), _crm(settings), LazyCrmStarter(settings))


# --------------------------------------------------------------------------- automation matrix


@router.get("/matrix")
async def automation_matrix(
    _: AdminUser = Depends(_read),
    settings: Settings = Depends(get_settings),
) -> dict:
    """The 20-row Sales Academy automation matrix as the journeys run it."""
    from app.modules.sales.domain.automation_matrix import MATRIX

    return {
        "matrix_only": settings.crm_matrix_only,
        "email_provider": settings.crm_email_provider,
        "bitrix_mode": settings.crm_bitrix_mode,
        "time_scale": settings.crm_time_scale,
        "rows": [
            {
                "row": r.row,
                "phase": r.phase,
                "anchor": r.anchor.value,
                "offset_minutes": int(r.offset.total_seconds() // 60),
                "channel": r.channel,
                "message": r.message,
                "tag": r.tag.value if r.tag else None,
            }
            for r in MATRIX
        ],
    }


@router.get("/email/status")
async def email_status(
    _: AdminUser = Depends(_read),
    settings: Settings = Depends(get_settings),
) -> dict:
    """SendPulse email readiness (read-only): SMTP activated, senders, whether CRM_EMAIL_FROM may send."""
    client = _sendpulse(settings)
    try:
        activated = await client.smtp_activated()
        senders = await client.senders()
    except SendPulseError as exc:
        raise _bad_gateway(exc) from exc
    sender = (settings.crm_email_from or "").lower()
    match = next((s for s in senders if str(s.get("email", "")).lower() == sender), None)
    return {
        "provider": settings.crm_email_provider,
        "smtp_activated": activated,
        "from": settings.crm_email_from,
        "from_allowed_for_smtp": bool(match and match.get("is_allowed_for_smtp") and match.get("status") == "Active"),
        "senders": senders,
        "fallback": "Resend (central sender, Reply-To the rep) while SMTP is not activated",
    }


@router.get("/leads/{lead_id}/tags")
async def lead_tags(
    lead_id: UUID,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
) -> dict:
    return {"lead_id": str(lead_id), "tags": await CrmRepository(session).tags_for(f"lead:{lead_id}")}


class LeadTagIn(BaseModel):
    tag: str = Field(min_length=3, max_length=91, description="`area:value`, e.g. campaign:ramadan")


@router.post("/leads/{lead_id}/tags", status_code=status.HTTP_201_CREATED)
async def add_lead_tag(
    lead_id: UUID,
    body: LeadTagIn,
    _: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Tag a lead by hand. Starts marketing flows triggered by this tag and mirrors it to
    ActiveCampaign. System tags (SA-*, booking-answer, event and form families) are refused."""
    from app.modules.sales.application.admin_crm import LeadTagService

    return await LeadTagService(CrmRepository(session), settings).add(lead_id, body.tag)


@router.delete("/leads/{lead_id}/tags/{tag}")
async def remove_lead_tag(
    lead_id: UUID,
    tag: str,
    _: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Remove a manual tag from the lead (the marketing contact and ActiveCampaign keep it)."""
    from app.modules.sales.application.admin_crm import LeadTagService

    return await LeadTagService(CrmRepository(session), settings).remove(lead_id, tag)


@router.post("/campaigns/webinar", status_code=status.HTTP_202_ACCEPTED)
async def webinar_campaign(
    body: WebinarCampaignIn,
    _: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Row 20: email a webinar invitation to everyone tagged ``audience_tag``.
    ``dry_run`` (default) only counts the audience; a campaign id runs once."""
    from app.modules.sales.domain.policies import BusinessCalendar
    from app.modules.messaging.infrastructure.b2b_emails import arabic_date, arabic_time

    starts = body.starts_at.astimezone(BusinessCalendar().tz)
    audience = await CrmRepository(session).tagged(body.audience_tag, exclude=body.exclude_tags)
    if body.dry_run:
        return {"dry_run": True, "audience": len(audience), "sample": [row["email"] for row in audience[:5]]}
    campaign = {
        "audience_tag": body.audience_tag,
        "exclude_tags": body.exclude_tags,
        "webinar": {
            "title": body.title,
            "date_label": arabic_date(starts),
            "time_label": arabic_time(starts) + " (بتوقيت السعودية)",
            "platform": body.platform,
            "speaker_name": body.speaker_name,
            "speaker_title": body.speaker_title,
            "link": body.link,
            "lines": body.lines,
            "link_label": body.link_label,
        },
    }
    try:
        workflow_id = await LazyCrmStarter(settings).start_webinar(body.campaign_id, campaign)
    except Exception as exc:  # noqa: BLE001 - WorkflowAlreadyStartedError or Temporal down
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Campaign not started: {exc}") from exc
    return {"dry_run": False, "audience": len(audience), "workflow_id": workflow_id}


MEETING_DONE_STAGE = CrmStageSpec(id="UC_MEETDONE", name="Meeting Done", sort=60, color="#2FC6F6")
SETUP_FIELDS = (
    FieldSpec(
        key=CustomField.TAGS.value,
        label="Sales Academy tags",
        multiple=True,
        labels={"en": "Sales Academy tags", "ar": "وسوم أكاديمية المبيعات"},
    ),
    # Ticked by the rep when the customer answered by email or phone: every hesitant-customer
    # sequence and the nurture series stop.
    FieldSpec(
        key=CustomField.REPLIED.value,
        label="Customer replied (stop follow-ups)",
        type="boolean",
        labels={"en": "Customer replied (stop follow-ups)", "ar": "العميل ردّ (أوقف المتابعات الآلية)"},
    ),
)
SETUP_FIELD_SETTINGS = {CustomField.TAGS.value: "crm_tags_field", CustomField.REPLIED.value: "crm_replied_field"}
# Company pages (application/company_pages.py): what the rep fills on the deal and the links we write.
SETUP_DEAL_FIELDS = (
    (FieldSpec(key=CustomField.OFFER_USERS.value, label="Offer: users", type="integer",
               labels={"en": "Offer: users", "ar": "العرض: عدد المستخدمين"}), "crm_offer_users_field"),
    (FieldSpec(key=CustomField.OFFER_YEARS.value, label="Offer: years", type="integer",
               labels={"en": "Offer: years", "ar": "العرض: مدة الاشتراك (سنوات)"}), "crm_offer_years_field"),
    (FieldSpec(key=CustomField.OFFER_DISCOUNT.value, label="Offer: extra discount %", type="double",
               labels={"en": "Offer: extra discount %", "ar": "العرض: خصم إضافي %"}), "crm_offer_discount_field"),
    (FieldSpec(key=CustomField.OFFER_URL.value, label="Offer page link", type="url",
               labels={"en": "Offer page link", "ar": "رابط عرض السعر"}), "crm_offer_url_field"),
    (FieldSpec(key=CustomField.ONBOARDING_URL.value, label="Onboarding page link", type="url",
               labels={"en": "Onboarding page link", "ar": "رابط صفحة التهيئة"}), "crm_onboarding_url_field"),
    (FieldSpec(key=CustomField.NEEDS_URL.value, label="Needs analysis page link", type="url",
               labels={"en": "Needs analysis page link", "ar": "رابط نموذج تحليل الاحتياج"}), "crm_needs_url_field"),
)


def _ladder_statuses(settings: Settings) -> list[tuple[CrmStageSpec, str]]:
    """The no-answer statuses and the nurture status, ids from settings, names/sort from the defaults."""
    from app.modules.sales.domain.no_answer import DEFAULT_NO_ANSWER_STATUSES, DEFAULT_NURTURE_STATUS, rules_from

    rules = rules_from(settings)
    if not rules.enabled:
        return []
    specs: list[tuple[CrmStageSpec, str]] = []
    for index, status_id in enumerate(rules.statuses):
        _, name, sort = DEFAULT_NO_ANSWER_STATUSES[min(index, len(DEFAULT_NO_ANSWER_STATUSES) - 1)]
        if index >= len(DEFAULT_NO_ANSWER_STATUSES):
            name, sort = f"No Answer {index + 1} / لم يرد {index + 1}", sort + index
        specs.append((CrmStageSpec(id=status_id, name=name, sort=sort, color="#FF5752"), "no_answer"))
    if rules.nurture_status:
        _, name, sort = DEFAULT_NURTURE_STATUS
        specs.append((CrmStageSpec(id=rules.nurture_status, name=name, sort=sort, color="#FFA900"), "nurture"))
    return specs


@router.post("/setup/ensure")
async def ensure_matrix_setup(
    dry_run: bool = Query(default=True),
    _: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """What the matrix needs in the CRM: the lead statuses "Meeting Done" (attended), No Answer 1/2/3 and
    «متردد / Nurturing» (the no-answer ladder), the SA-* tags
    field and the "customer replied" checkbox on leads and deals, and the company-page deal fields
    (offer users / years / discount, offer and onboarding links). Idempotent; needs an
    administrator webhook."""
    crm = _crm(settings)
    report: list[dict] = []
    resolved_keys: dict[str, str] = {}
    try:
        if crm.capabilities.custom_stages:
            statuses = await crm.list_stages(EntityKind.LEAD)
            done = next(
                (s for s in statuses if s.id == MEETING_DONE_STAGE.id or s.name.lower() == MEETING_DONE_STAGE.name.lower()),
                None,
            )
            if done:
                report.append({"item": "lead status Meeting Done", "action": "exists", "id": done.id})
            elif dry_run:
                report.append({"item": "lead status Meeting Done", "action": "would_create"})
            else:
                await crm.ensure_stage(EntityKind.LEAD, MEETING_DONE_STAGE)
                report.append({"item": "lead status Meeting Done", "action": "created"})
            # The no-answer ladder (domain/no_answer.py): No Answer 1/2/3 and «متردد / Nurturing».
            for spec, key in _ladder_statuses(settings):
                found = next((st for st in statuses if st.id == spec.id or st.name.lower() == spec.name.lower()), None)
                item = f"lead status {spec.name}"
                if found:
                    resolved_keys[found.id] = key
                    entry = {"item": item, "action": "exists", "id": found.id}
                    if found.id != spec.id:
                        entry["warning"] = (f"configured id is {spec.id}: set CRM_LEAD_NO_ANSWER_STATUS_IDS / "
                                            "CRM_LEAD_NURTURE_STATUS_ID to the portal's id")
                    report.append(entry)
                elif dry_run:
                    report.append({"item": item, "action": "would_create", "id": spec.id})
                else:
                    await crm.ensure_stage(EntityKind.LEAD, spec)
                    resolved_keys[spec.id] = key
                    report.append({"item": item, "action": "created", "id": spec.id})
        for spec in SETUP_FIELDS if crm.capabilities.custom_fields else ():
            code = getattr(settings, SETUP_FIELD_SETTINGS[spec.key], None)
            if not code:
                continue
            for kind in (EntityKind.LEAD, EntityKind.DEAL):
                item = f"{kind.value} field {code}"
                if await crm.custom_field_exists(kind, spec.key):
                    report.append({"item": item, "action": "exists"})
                elif dry_run:
                    report.append({"item": item, "action": "would_create"})
                else:
                    await crm.ensure_custom_field(kind, spec)
                    report.append({"item": item, "action": "created"})
        for spec, setting in SETUP_DEAL_FIELDS if crm.capabilities.custom_fields else ():
            code = getattr(settings, setting, None)
            if not code:
                continue
            item = f"deal field {code}"
            if await crm.custom_field_exists(EntityKind.DEAL, spec.key):
                report.append({"item": item, "action": "exists"})
            elif dry_run:
                report.append({"item": item, "action": "would_create"})
            else:
                await crm.ensure_custom_field(EntityKind.DEAL, spec)
                report.append({"item": item, "action": "created"})
        if not dry_run:
            await sync_stage_map(CrmRepository(session), crm, sales_category_id=settings.crm_deal_category_id or 0)
            await CrmRepository(session).set_stage_key(
                entity_type="lead", bitrix_stage_id=MEETING_DONE_STAGE.id, semantic_key="attended"
            )
            for status_id, key in resolved_keys.items():
                # Pinned: Bitrix gives statuses sorted after "Good Lead" the failure semantics, which
                # would otherwise read as junk.
                await CrmRepository(session).set_stage_key(entity_type="lead", bitrix_stage_id=status_id, semantic_key=key)
    except CrmError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    return {"dry_run": dry_run, "items": report}



# --------------------------------------------------------------------------- landing-page forms


@router.get("/forms")
async def list_forms(_: AdminUser = Depends(_read), settings: Settings = Depends(get_settings)) -> list[dict]:
    """Configured forms, their recipients and whether the webhook secret is set (never shown)."""
    from app.modules.sales.application.forms import forms_for

    return [
        {
            "form_key": form.key,
            "title": form.title,
            "webhook_path": f"/api/v1/crm/forms/{form.key}",
            "notify": list(form.notify),
            "fallback": list(form.fallback),
            "forward_url": form.forward_url,
            "secret_configured": bool(form.secret),
        }
        for form in forms_for(settings).values()
    ]


@router.get("/forms/submissions")
async def list_form_submissions(
    form_key: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
) -> dict:
    import json as _json

    rows, total = await CrmRepository(session).list_form_submissions(form_key=form_key, limit=limit, offset=offset)
    items = []
    for row in rows:
        item = {k: (str(v) if k == "submission_id" else v) for k, v in row.items() if k != "payload_json"}
        item["fields"] = _json.loads(row["payload_json"] or "{}")
        items.append(item)
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@router.post("/forms/submissions/{submission_id}/notify")
async def resend_form_notification(
    submission_id: UUID,
    _: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Send the "new submission" email again (e.g. after fixing the recipients)."""
    from app.modules.sales.application.forms import FormNotifier
    from app.modules.messaging.application.services import NotificationService
    from app.modules.messaging.infrastructure.resend_adapter import ResendEmailSender

    repo = CrmRepository(session)
    row = await repo.get_form_submission(str(submission_id))
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Submission not found")
    outcome = await FormNotifier(repo, NotificationService(ResendEmailSender(settings)), settings).notify(row)
    return {"submission_id": str(submission_id), "status": outcome}



@router.get("/provider/status")
@router.get("/bitrix/status", include_in_schema=False)  # B2C path, kept for the cutover
async def crm_provider_status(_: AdminUser = Depends(_read), settings: Settings = Depends(get_settings)) -> dict:
    """Which CRM provider is selected, which endpoints answer (webhook vs fallback) and a live probe."""
    name = crm_provider_name(settings)
    if name == "simulator":
        return {"provider": name, "mode": "simulate", "endpoints": []}
    crm = _crm(settings)
    return {
        "provider": crm.name,
        "mode": "live",
        "probe": await crm.probe(),
        "endpoints": [
            {"endpoint": item.name, "available": item.available, "detail": item.detail} for item in crm.health()
        ],
    }


# --------------------------------------------------------------------------- marketing snapshot (cutover)


@router.post("/marketing/snapshot", status_code=status.HTTP_202_ACCEPTED)
async def publish_marketing_snapshot(
    _: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
) -> dict:
    """Tell marketing every lead it should know (``sales.contact_snapshot``): the contact's lead and
    CRM ids, and who unsubscribed. Run once after the cutover data copy; safe to repeat."""
    from datetime import UTC, datetime

    from app.platform import events as platform_events

    repo = CrmRepository(session)
    run = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    unsubscribed = set(await repo.unsubscribed_emails())
    queued, after = 0, None
    seen: set[str] = set()
    while True:
        rows = await repo.lead_contacts(after=after, limit=500)
        if not rows:
            break
        for row in rows:
            email = str(row["email"]).strip()
            seen.add(email.lower())
            queued += await platform_events.publish_now(platform_events.IntegrationEvent(
                "sales.contact_snapshot",
                f"snapshot:{run}:lead:{row['lead_id']}",
                {
                    "email": email,
                    "lead_id": str(row["lead_id"]),
                    "full_name": row.get("full_name"),
                    "company": row.get("company"),
                    "crm_lead_id": row.get("bitrix_lead_id"),
                    "crm_deal_id": row.get("bitrix_deal_id"),
                    "unsubscribed": email.lower() in unsubscribed,
                },
            ))
        after = rows[-1]["created_at"]
    for email in sorted(unsubscribed - seen):  # unsubscribed from a webinar list, never a lead
        queued += await platform_events.publish_now(platform_events.IntegrationEvent(
            "sales.contact_snapshot", f"snapshot:{run}:email:{email}", {"email": email, "unsubscribed": True}
        ))
    logger.info("crm_marketing_snapshot", extra={"queued": queued})
    return {"run": run, "queued": queued}



# --------------------------------------------------------------------------- company pages


class CompanyPageIn(BaseModel):
    # Offer / onboarding pages need a deal; a needs page may be made for a company without one.
    bitrix_deal_id: int | None = Field(default=None, gt=0)
    kind: Literal["offer", "onboarding", "needs"] = "offer"
    company: str | None = Field(default=None, max_length=200)
    slug: str | None = Field(default=None, max_length=48, description="Needs pages: link slug, e.g. sasco")


@router.get("/pages")
async def list_company_pages(
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> list[dict]:
    from app.modules.sales.domain.offer_pricing import page_url

    from app.modules.sales.application.company_pages import page_base
    from app.modules.sales.application.needs_pages import NeedsPageService
    from app.modules.sales.domain import needs_form
    from app.modules.sales.infrastructure.needs_repository import NeedsRepository

    rows = await CrmRepository(session).list_company_pages(limit=limit)
    needs = await NeedsRepository(session).responses_for([r["page_hash"] for r in rows if r["kind"] == "needs"])
    repo = CrmRepository(session)
    for row in rows:
        row["url"] = page_url(page_base(settings, row["kind"]), row["kind"], row["slug"], row["page_hash"])
        if row["kind"] == "needs":
            response = needs.get(row["page_hash"]) or {}
            step = None
            if response.get("status") == "draft" and response.get("current_step"):
                # Where the company stopped, by the page's own form (few needs pages: one read each).
                page = await repo.get_company_page(row["page_hash"])
                if page is not None:
                    step = needs_form.step_position(NeedsPageService.form_of(page), response["current_step"])
            row["needs"] = {
                "status": response.get("status") or "new",
                "progress_pct": int(response.get("progress_pct") or 0),
                "submitted_at": response.get("submitted_at"),
                "updated_at": response.get("updated_at"),
                "respondent_name": response.get("respondent_name"),
                "people": int(response.get("people") or 0),
                "versions": int(response.get("versions") or 0),
                "step": step,
            }
    return rows


def _stage_ids(raw: str | None) -> list[str]:
    return [part.strip() for part in str(raw or "").split(",") if part.strip()]


@router.get("/pages/candidates")
async def company_page_candidates(
    kind: Literal["offer", "onboarding", "needs"] = "offer",
    q: Annotated[str | None, Query(max_length=120)] = None,
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Deals that can get this kind of page now, read live from the CRM (newest first, 50 max):
    offer = the offer-page stages plus the hesitant stage, onboarding = the won stages. Each item
    says whether a live page of this kind already exists."""
    from app.modules.sales.application.company_pages import page_base
    from app.modules.sales.domain.offer_pricing import page_url

    repo = CrmRepository(session)
    stages = _stage_ids(settings.crm_onboarding_page_stages if kind == "onboarding" else settings.crm_offer_page_stages)
    if kind == "needs":  # any open deal of ours may get one: the offer stages plus the earlier pipeline stages
        semantic = await repo.stage_map("deal")
        stages = list(dict.fromkeys([*(stage for stage, key in semantic.items() if key != "lost"), *stages]))
    if kind in ("offer", "needs"):
        semantic = await repo.stage_map("deal")
        stages += [stage for stage, key in semantic.items() if key == "hesitant" and stage not in stages]
    if not stages:
        return {"kind": kind, "stages": [], "items": []}
    crm = _crm(settings)
    pipeline = None if settings.crm_deal_category_id is None else str(settings.crm_deal_category_id)
    try:
        deals = await crm.list_deals(pipeline=pipeline, statuses=stages, limit=50)
        try:
            names = {stage.id: stage.name for stage in await crm.list_stages(EntityKind.DEAL, pipeline)}
        except CrmError:
            names = {}
    except CrmError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    live: dict[tuple[int, str], dict] = {}
    for page in await repo.list_company_pages(limit=500):  # newest first: keep the first live one
        key = (int(page["bitrix_deal_id"] or 0), page["kind"])
        if page["revoked_at"] is None and key not in live:
            live[key] = page

    users: dict[str, str | None] = {}
    for deal in deals:
        uid = deal.assignee_id
        if uid and uid not in users:
            try:
                user = await crm.get_user(uid)
            except CrmError:
                user = None
            users[uid] = user.name if user else None

    needle = (q or "").strip().lower()
    items = []
    for deal in deals:
        deal_id = int(deal.ref.id)
        page = live.get((deal_id, kind))
        item = {
            "bitrix_deal_id": deal_id,
            "title": deal.title,
            "company": deal.company,
            "contact_name": deal.full_name or None,
            "email": deal.email,
            "stage_id": deal.status,
            "stage_name": names.get(deal.status or "", deal.status),
            "amount": float(deal.amount) if deal.amount is not None else None,
            "currency": deal.currency,
            "assignee_id": deal.assignee_id,
            "assignee_name": users.get(deal.assignee_id or ""),
            "modified_at": deal.modified_at,
            "crm_url": crm.record_url(deal.ref),
            "page": (
                {
                    "hash": page["page_hash"],
                    "url": page_url(page_base(settings, page["kind"]), page["kind"], page["slug"], page["page_hash"]),
                    "views": page["views"],
                    "created_at": page["created_at"],
                }
                if page
                else None
            ),
        }
        hay = " ".join(str(v or "") for v in (deal_id, deal.title, deal.company, deal.full_name, deal.email)).lower()
        if needle and needle not in hay:
            continue
        items.append(item)
    return {
        "kind": kind,
        "stages": [{"id": stage, "name": names.get(stage, stage)} for stage in stages],
        "items": items,
        "read_only": _mirror_active(settings),
    }


MIRROR_READ_ONLY = (
    "Read-only until the cutover: live deals still run on the B2C backend, which creates their pages "
    "(this backend mirrors them every few minutes)."
)


def _mirror_active(settings: Settings) -> bool:
    from app.modules.sales.infrastructure.b2c_mirror import mirror_configured

    return mirror_configured(settings) and not settings.crm_enabled


@router.post("/pages")
async def create_company_page(
    body: CompanyPageIn,
    admin: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Create (or refresh) the offer / onboarding page of a deal now, whatever its stage; or a
    needs-analysis page for a deal or for a company without a deal (``company``)."""
    from app.modules.sales.application.company_pages import CompanyPageService

    if _mirror_active(settings):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=MIRROR_READ_ONLY)
    if body.kind == "needs":
        from app.modules.sales.application.needs_pages import NeedsError, NeedsPageService
        from app.modules.sales.infrastructure.needs_repository import NeedsRepository

        if not body.bitrix_deal_id and not (body.company or "").strip():
            raise HTTPException(status_code=422, detail="bitrix_deal_id or company is required")
        needs = NeedsPageService(
            CrmRepository(session), NeedsRepository(session), _crm(settings) if body.bitrix_deal_id else None, settings
        )
        try:
            page = await needs.create(bitrix_deal_id=body.bitrix_deal_id, company=body.company, slug=body.slug,
                                      created_by=f"admin:{getattr(admin, 'email', '')}")
        except NeedsError as exc:
            code = 404 if exc.code in {"deal_not_found", "not_found"} else 422
            raise HTTPException(status_code=code, detail=exc.code) from exc
        except CrmError as exc:
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
        return {"hash": page["page_hash"], "kind": page["kind"], "url": needs.url(page), "config": None}
    if not body.bitrix_deal_id:
        raise HTTPException(status_code=422, detail="bitrix_deal_id is required")

    service = CompanyPageService(CrmRepository(session), _crm(settings), settings)
    try:
        page = await service.ensure_for_deal(body.bitrix_deal_id, body.kind, created_by=f"admin:{getattr(admin, 'email', '')}")
    except CrmError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    if page is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="deal not found")
    return {"hash": page["page_hash"], "kind": page["kind"], "url": service.url(page), "config": page.get("config")}


@router.post("/pages/{page_hash}/revoke")
async def revoke_company_page(
    page_hash: str,
    _: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """The link stops working (404); the deal's next proposal / won stage makes a new one."""
    if _mirror_active(settings):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=MIRROR_READ_ONLY)
    revoked = await CrmRepository(session).revoke_company_page(page_hash)
    if not revoked:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="page not found or already revoked")
    return {"hash": page_hash, "revoked": True}
