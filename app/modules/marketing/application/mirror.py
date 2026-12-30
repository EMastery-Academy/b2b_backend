"""Sales -> marketing: what a ``sales.milestone`` / ``sales.form_submitted`` event changes.

``sales.milestone`` payload (built by sales/workflows/activities.py, a snapshot: marketing never
reads sales tables)::

    tag            SA-* milestone tag, or None
    event          lifecycle event without a tag (deal_lost), or None
    flags          contact flags (["flag:duplicate"])
    lead_id, entity ("lead"|"deal"), crm_id, crm_lead_id, crm_deal_id
    email, phone (normalised), customer_name (first name), company, owner (rep name)
    deal_value, currency, loss_reason, meeting_at (Riyadh text)
    lead           the crm.leads row (JSON; booking answers in payload_json)

Three effects, in this order:
1. the marketing contact is linked to the lead (lead id + CRM ids), always: the known-visitor
   endpoint and the automation gate read it;
2. backend automations: tags mirrored, the automations the lifecycle event routes to started,
   intent scored, the invited decision maker routed (A01, A05). Raises on failure: the outbox
   retries, and every write is idempotent;
3. ActiveCampaign mirror: tags, contact fields, custom event, the invitee's own contact.
   Best effort: logged, never retried (AC event tracking is not idempotent).
"""

from __future__ import annotations

import logging
from typing import Any

from app.core.config import Settings, get_settings
from app.modules.marketing.application.automations import MarketingAutomations, automations_on
from app.modules.marketing.domain.events import (
    EVENT_FOR_TAG,
    STAGE_TAG_FOR_EVENT,
    MarketingEvent,
    Tag,
    assessment_fields,
    contact_fields,
    event_data,
    event_tag,
)
from app.modules.marketing.domain.intent import email_key
from app.modules.marketing.domain.segmentation import LeadSegment, lead_segment
from app.modules.marketing.infrastructure.database import marketing_session
from app.modules.marketing.infrastructure.repositories import MarketingRepository
from app.modules.messaging.application.b2b_email import recipient_allowed
from app.platform.events import IntegrationEvent

logger = logging.getLogger("app.marketing.mirror")

# crm.leads.source -> the form:<name> tag (docs/segmntations.md A01 triggers on form:booking).
FORM_TAG = {"booking_form": "booking", "direct_form": "direct", "fallback": "booking_fallback", "bitrix": "bitrix"}


def _segment(settings: Settings, row: dict[str, Any] | None) -> LeadSegment | None:
    if not getattr(settings, "crm_segmentation_enabled", True) or not row:
        return None
    try:
        return lead_segment(row)
    except Exception:  # noqa: BLE001 - segmentation never blocks the mirror
        logger.exception("crm_segment_failed")
        return None


def _event(value: Any) -> MarketingEvent | None:
    try:
        return MarketingEvent(str(value)) if value else None
    except ValueError:
        return None


# =========================================================================== entry points


async def on_sales_milestone(event: IntegrationEvent, *, sync=None) -> None:  # noqa: ANN001
    """``sync`` replaces activecampaign_client.sync_b2b_contact (tests)."""
    settings = get_settings()
    p = event.payload
    email = str(p.get("email") or "").strip()
    if not email:
        return
    await _link_contact(p, email)
    tag, explicit, flags = p.get("tag"), _event(p.get("event")), [str(f) for f in p.get("flags") or []]
    email_allowed = recipient_allowed(settings, email)

    if automations_on(settings) and email_allowed:
        async with marketing_session() as session:
            service = MarketingAutomations(MarketingRepository(session), settings)
            if tag:
                await _automations(settings, service, p, str(tag), email)
            if flags:
                await service.record(email=email, tags=flags)

    if not settings.activecampaign_b2b_enabled:
        return
    sync = sync or _sync_b2b_contact
    if tag and (email_allowed or recipient_allowed(settings, p.get("phone"))):
        await _tag_activecampaign(settings, sync, p, str(tag), email)
    if explicit is not None and email_allowed:
        await _sync_activecampaign(settings, sync, p, email, tags=[], event=explicit)
    if flags and email_allowed:
        try:  # A11: AC automations can exclude or merge flagged contacts
            await sync(settings, email=email, tags=flags)
        except Exception as exc:  # noqa: BLE001
            logger.warning("crm_flag_activecampaign_failed", extra={"error": str(exc)[:200]})


async def on_form_submitted(event: IntegrationEvent, *, sync=None) -> None:  # noqa: ANN001
    """``sales.form_submitted`` {form_key, email, full_name, phone, company}: the AC contact
    (base tags + ``form:<key>`` + list + lead_created). Best effort, like the milestone mirror.

    ``lead_created`` false (assessments): no event or stage, and the assessments' own list instead of
    the B2B one, so nothing that is written for people who asked for a consultation starts. The
    result and the person's details (``assessment``) go into contact fields."""
    settings = get_settings()
    p = event.payload
    email = str(p.get("email") or "").strip()
    if not settings.activecampaign_b2b_enabled or not email:
        return
    from app.modules.integrations.infrastructure.activecampaign.client import parse_tags

    source = f"form:{p.get('form_key')}"
    company = p.get("company")
    is_lead = p.get("lead_created", True)
    stage = MarketingEvent.LEAD_CREATED if is_lead else None
    own_list = None if is_lead else settings.activecampaign_b2b_assessment_list_id
    try:
        await (sync or _sync_b2b_contact)(
            settings,
            email=email,
            full_name=p.get("full_name"),
            phone=p.get("phone"),
            tags=[*parse_tags(settings.activecampaign_b2b_base_tags), source, *(p.get("tags") or []),
                  *([event_tag(stage)] if stage else [])],
            subscribe=is_lead or bool(own_list),
            list_id=own_list,
            fields={**contact_fields(lead_row=None, company=company, stage=stage, source=source),
                    **assessment_fields(p.get("assessment") or {})},
            event=stage.value if stage else None,
            event_data=event_data(source=source, company=company),
        )
    except Exception as exc:  # noqa: BLE001 - marketing mirror; never blocks the submission
        logger.warning("crm_form_activecampaign_failed", extra={"form": p.get("form_key"), "error": str(exc)[:200]})


async def on_contact_snapshot(event: IntegrationEvent) -> None:
    """``sales.contact_snapshot`` (admin, after the cutover copy): link the contact to its lead and
    keep an unsubscribe. No ActiveCampaign call, no automation start."""
    p = event.payload
    email = str(p.get("email") or "").strip()
    if not email:
        return
    async with marketing_session() as session:
        await MarketingRepository(session).upsert_marketing_contact(
            email_key=email_key(email),
            email=email,
            tags=[Tag.UNSUBSCRIBED.value] if p.get("unsubscribed") else [],
            full_name=p.get("full_name"),
            company=p.get("company"),
            lead_id=p.get("lead_id"),
            fields={"crm_lead_id": p.get("crm_lead_id"), "crm_deal_id": p.get("crm_deal_id")},
        )


async def on_company_page_linked(event: IntegrationEvent) -> None:
    """``sales.company_page_linked`` {email, lead_id, kind, url, company}: the contact's own offer /
    onboarding page, for ``{offer_url}`` / ``{onboarding_url}`` in automation emails."""
    p = event.payload
    email = str(p.get("email") or "").strip()
    url = str(p.get("url") or "")
    if not email or not url.startswith("https://"):
        return
    field = "offer_url" if p.get("kind") == "offer" else "onboarding_url"
    async with marketing_session() as session:
        await MarketingRepository(session).upsert_marketing_contact(
            email_key=email_key(email),
            email=email,
            tags=[],
            company=p.get("company"),
            lead_id=p.get("lead_id"),
            fields={field: url},
        )


async def on_company_page_viewed(event: IntegrationEvent) -> None:
    """``sales.company_page_viewed`` {email, lead_id, kind, signal, detail}: the ``offer_viewed``
    intent signal (scored once per KSA day; idempotent)."""
    settings = get_settings()
    p = event.payload
    email = str(p.get("email") or "").strip()
    if not email or not automations_on(settings):
        return
    async with marketing_session() as session:
        await MarketingAutomations(MarketingRepository(session), settings).signals(
            email=email, codes=[], daily=[str(p.get("signal") or "offer_viewed")], detail=str(p.get("detail") or "offer_page")
        )


async def _sync_b2b_contact(settings: Settings, **kwargs: Any) -> Any:
    from app.modules.integrations.infrastructure.activecampaign.client import sync_b2b_contact

    return await sync_b2b_contact(settings, **kwargs)


# =========================================================================== contact link


async def on_stage_changed(event: IntegrationEvent) -> None:
    """``sales.stage_changed`` {email, lead_id, entity, stage, crm_lead_id, crm_deal_id}: start the
    custom flows whose trigger is this CRM stage, and answer flow runs waiting for it."""
    from app.modules.marketing.application.flows import FlowDispatcher, flows_on

    settings = get_settings()
    p = event.payload
    email = str(p.get("email") or "").strip()
    stage = str(p.get("stage") or "")
    if not email or not stage or not flows_on(settings) or not recipient_allowed(settings, email):
        return
    await _link_contact({**p, "customer_name": p.get("full_name")}, email)
    async with marketing_session() as session:
        repo = MarketingRepository(session)
        contact = await repo.get_marketing_contact(email_key(email))
        tags = list((contact or {}).get("tags") or [])
        started = await FlowDispatcher(repo, settings).occurred(
            email=email, occurrences=[("stage", stage)], tags=tags, lead_id=p.get("lead_id"))
    if started:
        logger.info("crm_stage_flows_started", extra={"stage": stage, "workflows": started})


async def _link_contact(p: dict[str, Any], email: str) -> None:
    lead = p.get("lead") or {}
    async with marketing_session() as session:
        await MarketingRepository(session).upsert_marketing_contact(
            email_key=email_key(email),
            email=email,
            tags=[],
            full_name=lead.get("full_name") or p.get("customer_name"),
            company=p.get("company") or lead.get("company"),
            lead_id=p.get("lead_id"),
            fields={"crm_lead_id": p.get("crm_lead_id"), "crm_deal_id": p.get("crm_deal_id")},
        )


# =========================================================================== backend automations


async def _automations(settings: Settings, service: MarketingAutomations, p: dict[str, Any], tag: str, email: str) -> None:
    """An SA-* milestone: mirror the tags AC gets onto the marketing contact, start the automations
    the lifecycle event routes to (A01), score intent, and route the invited decision maker (A05)."""
    lead = p.get("lead") or {}
    event = EVENT_FOR_TAG.get(tag)
    intake = tag == Tag.REGISTERED.value
    segment = _segment(settings, lead) if tag in (Tag.REGISTERED.value, Tag.BOOKED.value) else None
    tags = [tag]
    if intake:
        source = lead.get("source")
        tags += [*([f"form:{FORM_TAG.get(source, source)}"] if source else []), *(segment.tags() if segment else ["stage:lead"])]
    if event is not None:
        stage_tag = STAGE_TAG_FOR_EVENT.get(event)
        tags += [*([stage_tag] if stage_tag else []), event_tag(event)]
    await service.record(
        email=email,
        tags=tags,
        event=event.value if event else None,
        full_name=lead.get("full_name") or p.get("customer_name"),
        company=p.get("company"),
        lead_id=p.get("lead_id"),
    )
    if intake and segment is not None:
        await service.signals(email=email, codes=[*segment.behavior, *(["mql"] if segment.mql else [])], detail="intake")
    if event == MarketingEvent.DEMO_REQUESTED:
        await service.signals(email=email, codes=[], daily=["demo_requested"], detail="booked")
    invite = segment.invite_email if segment is not None else None
    invite_event = (
        MarketingEvent.DM_INVITED if intake else MarketingEvent.DM_MEETING_BOOKED if tag == Tag.BOOKED.value else None
    )
    if invite and invite_event and recipient_allowed(settings, invite):
        await service.record(
            email=invite,
            tags=["invite:dm", event_tag(invite_event)],
            event=invite_event.value,
            company=p.get("company") or lead.get("company"),
            fields={
                "invited_by": lead.get("full_name") or p.get("customer_name"),
                "meeting_at": p.get("meeting_at") if invite_event == MarketingEvent.DM_MEETING_BOOKED else None,
            },
        )


# =========================================================================== ActiveCampaign


async def _tag_activecampaign(settings: Settings, sync, p: dict[str, Any], tag: str, email: str) -> bool:  # noqa: ANN001
    """Mirror one SA-* tag to the ActiveCampaign contact.

    SA-Registered (intake) also applies the base tags + ``form:<source>`` and the list. A tag
    with a lifecycle event (domain/events.py) also applies ``evt:<event>``, refreshes the
    B2B contact fields and sends the custom event."""
    from app.modules.integrations.infrastructure.activecampaign.client import parse_tags

    lead = p.get("lead") or {}
    tags = [tag]
    intake = tag == Tag.REGISTERED.value
    segment = _segment(settings, lead) if intake else None
    if intake:
        source = lead.get("source")
        tags = [
            *parse_tags(settings.activecampaign_b2b_base_tags),
            *([f"form:{FORM_TAG.get(source, source)}"] if source else []),
            *(segment.tags() if segment else []),
            tag,
        ]
    synced = await _sync_activecampaign(
        settings, sync, p, email, tags=tags, event=EVENT_FOR_TAG.get(tag), subscribe=intake, segment=segment
    )
    if segment is not None and segment.invite_email:
        await _sync_invitee(settings, sync, p, segment, MarketingEvent.DM_INVITED)
    elif tag == Tag.BOOKED.value:
        booked_segment = _segment(settings, lead)
        if booked_segment is not None and booked_segment.invite_email:
            await _sync_invitee(settings, sync, p, booked_segment, MarketingEvent.DM_MEETING_BOOKED)
    return synced


async def _sync_invitee(settings: Settings, sync, p: dict[str, Any], segment: LeadSegment, event: MarketingEvent) -> None:  # noqa: ANN001
    """A05 / S10: the decision maker the lead invited gets their own ActiveCampaign contact (tag
    invite:dm), named after the inviter, so an AC automation can send one personal invitation.
    No CRM lead and no sales journey for them."""
    from app.modules.integrations.infrastructure.activecampaign.client import parse_tags

    email = segment.invite_email
    if not email or not recipient_allowed(settings, email):
        return
    lead = p.get("lead") or {}
    fields = {
        "B2B_COMPANY": (p.get("company") or lead.get("company") or "")[:255],
        "B2B_INVITED_BY": (lead.get("full_name") or p.get("customer_name") or "")[:255],
        "B2B_SOURCE": "invite",
    }
    meeting = p.get("meeting_at") if event == MarketingEvent.DM_MEETING_BOOKED else None
    if meeting:
        fields["B2B_MEETING_AT"] = meeting
    try:
        await sync(
            settings,
            email=email,
            tags=[*parse_tags(settings.activecampaign_b2b_base_tags), "invite:dm", event_tag(event)],
            subscribe=True,
            fields={k: v for k, v in fields.items() if v},
            event=event.value,
            event_data=event_data(company=fields["B2B_COMPANY"], invited_by=fields["B2B_INVITED_BY"], meeting=meeting),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("crm_invitee_activecampaign_failed", extra={"error": str(exc)[:200]})


async def _sync_activecampaign(
    settings: Settings,
    sync,  # noqa: ANN001
    p: dict[str, Any],
    email: str,
    *,
    tags: list[str],
    event: MarketingEvent | None,
    subscribe: bool = False,
    segment: LeadSegment | None = None,
) -> bool:
    lead = p.get("lead") or {}
    is_deal = p.get("entity") == "deal"
    deal_value = p.get("deal_value") if is_deal else None
    loss_reason = p.get("loss_reason") if event == MarketingEvent.DEAL_LOST and is_deal else None
    fields: dict[str, str] = {}
    data = ""
    if event is not None:
        stage_tag = STAGE_TAG_FOR_EVENT.get(event)
        tags = [*tags, *([stage_tag] if stage_tag and stage_tag not in tags else []), event_tag(event)]
        owner = p.get("owner")
        fields = contact_fields(
            lead_row=lead,
            company=p.get("company"),
            stage=event,
            owner=owner,
            deal_value=deal_value,
            loss_reason=loss_reason,
            meeting_at=p.get("meeting_at") if event == MarketingEvent.DEMO_REQUESTED else None,
        )
        if segment is not None:
            fields = {**segment.fields(), **fields}
            # Leads born in the CRM carry no first-touch channel of their own: keep the form's.
            if lead.get("source") == "bitrix" and not segment.utm:
                fields.pop("B2B_CHANNEL", None)
        data = event_data(
            company=p.get("company"),
            source=lead.get("source"),
            deal_id=p.get("crm_id") if is_deal else lead.get("bitrix_deal_id"),
            lead_id=p.get("crm_id") if not is_deal else lead.get("bitrix_lead_id"),
            value=fields.get("B2B_DEAL_VALUE"),
            currency=p.get("currency") if deal_value else None,
            owner=owner,
            reason=loss_reason,
            segment=",".join(segment.segments) if segment else None,
            channel=segment.channel if segment else None,
        )
    try:
        await sync(
            settings,
            email=email,
            full_name=lead.get("full_name") or p.get("customer_name"),
            phone=p.get("phone"),
            tags=tags,
            subscribe=subscribe,
            fields=fields or None,
            event=event.value if event else None,
            event_data=data,
        )
        return True
    except Exception as exc:  # noqa: BLE001 - AC is a mirror; never retried
        logger.warning("crm_tag_activecampaign_failed", extra={"tags": ",".join(tags)[:200], "error": str(exc)[:200]})
        return False
