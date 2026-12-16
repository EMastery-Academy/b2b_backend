"""Temporal activities of the marketing automations (queue TEMPORAL_MARKETING_TASK_QUEUE).

Every side effect goes through the step guard (``crm.workflow_steps`` rows of the ``crm-mkt-*``
workflow): a row that already succeeded is never repeated. Activity names are the ones the B2C
backend registered (``crm_step``, ``crm_marketing_gate``…), so recorded histories keep replaying.

What marketing knows about a lead comes from ``sales.milestone`` events (the contact's tags,
name, company and CRM ids); a rep task is a ``marketing.sales_signal`` event, never a call into sales.
Custom flows (``FlowRunWorkflow``) use the same step guard plus ``crm_flow_gate``.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any

from temporalio import activity
from temporalio.exceptions import ApplicationError

from app.core.config import Settings, get_settings
from app.core.email_address import clean_email, email_issue
from app.modules.integrations.domain.errors import CrmError, CrmNotConfigured
from app.modules.integrations.domain.models import EntityKind, EntityRef, StageGroup
from app.modules.marketing.application import signals
from app.modules.marketing.application.automations import MarketingAutomations, automations_on
from app.modules.marketing.domain.automations import AUTOMATIONS, enabled, stop_reason
from app.modules.marketing.domain.events import Tag
from app.modules.marketing.domain.intent import WINDOW
from app.modules.marketing.domain.segmentation import with_utm
from app.modules.marketing.domain.unsubscribe import click_url, unsubscribe_url
from app.modules.marketing.infrastructure.database import marketing_session
from app.modules.marketing.infrastructure.repositories import MarketingRepository
from app.modules.messaging.application import b2b_email
from app.modules.messaging.infrastructure.b2b_emails import SalesEmailContext
from app.platform.calendar import BusinessCalendar

logger = logging.getLogger("app.marketing.activities")


class _Skip(Exception):
    """The row is deliberately not executed (no recipient, test filter, copy missing)."""


def _settings() -> Settings:
    return get_settings()


def _ksa_day(value: datetime) -> date:
    return value.astimezone(BusinessCalendar().tz).date()


def _crm_id(value: Any) -> int | None:
    text = str(value or "").strip()
    return int(text) if text.isdigit() and int(text) > 0 else None


def _crm_target(contact: dict[str, Any]) -> EntityRef | None:
    """The lead's deal, else the lead, as last reported by ``sales.milestone``."""
    fields = contact.get("fields") or {}
    if deal := _crm_id(fields.get("crm_deal_id")):
        return EntityRef(EntityKind.DEAL, str(deal))
    if lead := _crm_id(fields.get("crm_lead_id")):
        return EntityRef(EntityKind.LEAD, str(lead))
    return None


def _crm(settings: Settings):  # noqa: ANN202 - CrmProvider
    from app.modules.integrations.infrastructure.registry import crm_ready, get_crm_provider

    return get_crm_provider(settings) if settings.crm_enabled and crm_ready(settings) else None


async def _crm_closed(settings: Settings, contact: dict[str, Any]) -> str | None:
    """The CRM says the deal is lost / the lead is junk or deleted (no SA tag for those): stop.

    Read through the neutral port (stage group), so it needs no sales stage map."""
    target = _crm_target(contact)
    crm = _crm(settings) if target else None
    if crm is None or target is None:
        return None
    record = await crm.get(target)
    if target.kind == EntityKind.DEAL:
        if record is None:
            return "deal_deleted"
        return "deal:lost" if record.stage_group == StageGroup.LOST else None
    if record is None:
        return "lead_deleted"
    return "stage:junk" if record.stage_group == StageGroup.LOST else None


async def _crm_note(settings: Settings, contact: dict[str, Any], text: str) -> None:
    """Timeline note for the rep on the lead's deal (else lead). Best effort."""
    target = _crm_target(contact)
    if target is None:
        return
    try:
        crm = _crm(settings)
        if crm is not None:
            await crm.add_note(target, text)
    except Exception as exc:  # noqa: BLE001
        logger.warning("crm_marketing_comment_failed", extra={"error": str(exc)[:200]})


def _unsubscribed(contact: dict[str, Any]) -> bool:
    return Tag.UNSUBSCRIBED.value in (contact.get("tags") or [])


# =========================================================================== rows


def _fill_link(template: str, values: dict[str, str]) -> str:
    """``{onboarding_url}``-style placeholders in a template button URL; unknown ones -> ""."""

    class _Blank(dict):
        def __missing__(self, key: str) -> str:
            return ""

    try:
        return template.format_map(_Blank(values))
    except (ValueError, IndexError):
        return ""


async def _marketing_email(settings: Settings, params: dict[str, Any]) -> str:
    """One automation email: the first ready template of ``templates`` (variant, then base)."""
    issue = email_issue(params.get("email"))
    if issue:
        raise _Skip(issue)
    email_to = clean_email(params.get("email"))
    if not b2b_email.recipient_allowed(settings, email_to):
        raise _Skip("not_in_test_recipients")
    keys = [str(k) for k in params.get("templates") or []]
    async with marketing_session() as session:
        repo = MarketingRepository(session)
        template = await repo.ready_template(keys)
        contact = await repo.get_marketing_contact(params["email_key"]) or {}
    # A published studio document beats the marketing copy when its key is as specific or more.
    published = await b2b_email.published_documents(keys)
    copy_at = keys.index(str(template["template_key"])) if template is not None else len(keys)
    studio_key = next((k for k in keys[:copy_at] if k in published), None)
    if studio_key is not None:
        template = {"template_key": studio_key, "subject": "", "lines": [], "studio": True}
    if _unsubscribed(contact):
        raise _Skip("unsubscribed")
    unsubscribe = unsubscribe_url(settings.api_public_base_url, settings.crm_unsubscribe_secret, email_to)
    if b2b_email.is_production(settings) and not unsubscribe:
        raise _Skip("unsubscribe_link_unavailable (set CRM_UNSUBSCRIBE_SECRET)")
    if template is None:
        raise _Skip(f"copy_missing:{keys[-1] if keys else '-'}")
    key = str(template["template_key"])
    fields = contact.get("fields") or {}
    name = contact.get("full_name") or ""
    secret = settings.crm_unsubscribe_secret
    landing = with_utm(settings.crm_landing_form_url, source="crm_automation", medium="email", campaign=key)
    button = template.get("button_url") or landing
    # The contact's own company page (sales.company_page_linked), for {offer_url} / {onboarding_url}.
    page_links = {k: str(fields[k]) for k in ("offer_url", "onboarding_url") if fields.get(k)}
    if button and "{" in str(button):
        filled = _fill_link(str(button), page_links)
        button = filled if filled.startswith("https://") else landing
    ctx = SalesEmailContext(
        recipient_name=str(name).split()[0] if str(name).split() else "عميلنا العزيز",
        company=contact.get("company"),
        reply_url=click_url(settings.api_public_base_url, secret, params["email_key"], landing, key),
        extra={
            "content": {
                "subject": template["subject"],
                "heading": template.get("heading"),
                "lines": template.get("lines") or [],
                "button_label": template.get("button_label"),
                "button_url": click_url(settings.api_public_base_url, secret, params["email_key"], button, key),
            },
            "invited_by": fields.get("invited_by"),
            "meeting_at_text": fields.get("meeting_at"),
            **page_links,
        },
        videos=b2b_email.video_links(settings),
        unsubscribe_url=unsubscribe,
        link_wrap=(
            (lambda url: click_url(settings.api_public_base_url, secret, params["email_key"], url, key))
            if template.get("studio") else None
        ),
    )
    try:
        ref = await b2b_email.send_b2b_email(settings, email_to, key, ctx)
    except b2b_email.EmailSkipped as exc:
        raise _Skip(str(exc)) from None
    except b2b_email.EmailNotSent as exc:
        raise ApplicationError(str(exc), type="CrmEmailFailed", non_retryable=True) from None
    if params.get("capped", True):
        async with marketing_session() as session:
            await MarketingRepository(session).mark_marketing_email(params["email_key"], datetime.now(timezone.utc))
    await _crm_note(settings, contact, f"✉️ أتمتة التسويق «{params.get('automation')}»: أُرسل البريد «{key}» إلى {email_to}.")
    return ref


async def _marketing_signal(params: dict[str, Any], step: str) -> str:
    """A rep task from an automation row (A06 pricing_return, A08 onboarding_handover): sales
    creates it from the ``marketing.sales_signal`` event."""
    email = params.get("email")
    if not email:
        raise _Skip("no_customer_email")
    await signals.publish_sales_signal(
        str(params["signal"]), email, {"automation": params.get("automation"), "row": params.get("row")},
        key=f"signal:{step}",
    )
    return "signal_queued"


async def _marketing_tags(settings: Settings, email: str | None, tags: list[str]) -> None:
    """Custom flow "add tag" step: mirror tags on the marketing contact (may start other flows)."""
    if not email or not automations_on(settings) or not b2b_email.recipient_allowed(settings, email):
        return
    try:
        async with marketing_session() as session:
            await MarketingAutomations(MarketingRepository(session), settings).record(email=email, tags=tags)
    except Exception as exc:  # noqa: BLE001 - best effort, like the B2C step
        logger.warning("crm_marketing_tags_failed", extra={"error": str(exc)[:200]})


async def _flow_comment(settings: Settings, cmd: dict[str, Any]) -> str:
    """Custom flow "CRM note" step on the lead's deal (else lead), through the neutral CRM port."""
    text = str((cmd.get("params") or {}).get("text") or "").strip()
    bitrix_id = _crm_id(cmd.get("bitrix_id"))
    if not text or bitrix_id is None or cmd.get("entity") not in (EntityKind.DEAL.value, EntityKind.LEAD.value):
        raise _Skip("no_bitrix_record")
    crm = _crm(settings)
    if crm is None:
        raise _Skip("crm_not_configured")
    return str(await crm.add_note(EntityRef(EntityKind(cmd["entity"]), str(bitrix_id)), text))


WHATSAPP_REQUESTED_EVENT = "marketing.whatsapp_requested"


async def _flow_whatsapp(cmd: dict[str, Any]) -> str:
    """Custom flow "WhatsApp template" step. Sending (templates, phone, consent, reply watch, the
    send log) belongs to sales, which marketing may not call: sales sends it from this event,
    deduped by the flow's workflow id + step key."""
    from app.platform import events as platform_events

    template = str((cmd.get("params") or {}).get("template") or "").strip()
    bitrix_id = _crm_id(cmd.get("bitrix_id"))
    if not template or bitrix_id is None or cmd.get("entity") not in (EntityKind.DEAL.value, EntityKind.LEAD.value):
        raise _Skip("no_bitrix_record")
    await platform_events.publish_now(platform_events.IntegrationEvent(
        WHATSAPP_REQUESTED_EVENT,
        f"flow-wa:{cmd['workflow_id']}:{cmd['step_key']}",
        {"workflow_id": cmd["workflow_id"], "step_key": cmd["step_key"], "template": template,
         "entity": cmd["entity"], "bitrix_id": bitrix_id, "lead_id": cmd.get("lead_id")},
    ))
    return "whatsapp_queued"


async def _flow_record(settings: Settings, cmd: dict[str, Any], kind: EntityKind) -> EntityRef:
    """The contact's CRM record of ``kind``: the step's target, else the other id the contact holds."""
    bitrix_id = _crm_id(cmd.get("bitrix_id"))
    if bitrix_id is not None and cmd.get("entity") == kind.value:
        return EntityRef(kind, str(bitrix_id))
    params = cmd.get("params") or {}
    key = params.get("email_key")
    contact = None
    if key:
        async with marketing_session() as session:
            contact = await MarketingRepository(session).get_marketing_contact(str(key))
    fields = (contact or {}).get("fields") or {}
    other = _crm_id(fields.get("crm_deal_id" if kind == EntityKind.DEAL else "crm_lead_id"))
    if other is None:
        raise _Skip(f"no_{kind.value}_for_contact")
    return EntityRef(kind, str(other))


async def _flow_move(settings: Settings, cmd: dict[str, Any]) -> str:
    """Move the contact's lead (``lead:<id>``) or deal (``deal:<id>``) to a stage. The CRM's own
    webhook then wakes the journey like a rep's move."""
    from app.modules.integrations.domain.models import RecordChanges

    stage = str((cmd.get("params") or {}).get("stage") or "")
    entity, _, status = stage.partition(":")
    if entity not in (EntityKind.LEAD.value, EntityKind.DEAL.value) or not status:
        raise _Skip("bad_stage")
    crm = _crm(settings)
    if crm is None:
        raise _Skip("crm_not_configured")
    target = await _flow_record(settings, cmd, EntityKind(entity))
    record = await crm.get(target)
    if record is None:
        raise _Skip(f"{entity}_deleted")
    if record.status == status:
        return f"{entity}:{target.id} already {status}"
    pipeline = None if entity == "lead" else (record.pipeline or "0")
    if not any(item.id == status for item in await crm.list_stages(EntityKind(entity), pipeline)):
        raise _Skip(f"stage_not_in_pipeline:{status}")
    await crm.update(target, RecordChanges(status=status))
    return f"{entity}:{target.id} {record.status}->{status}"


async def _flow_update(settings: Settings, cmd: dict[str, Any]) -> str:
    """Set a few fields (``flows.CRM_UPDATE_FIELDS``) on the step's target lead or deal."""
    from app.modules.integrations.application.ports import CrmAdmin
    from app.modules.marketing.domain.flows import CRM_UPDATE_FIELDS

    fields = {k: v for k, v in dict((cmd.get("params") or {}).get("fields") or {}).items() if k in CRM_UPDATE_FIELDS}
    bitrix_id = _crm_id(cmd.get("bitrix_id"))
    if not fields or bitrix_id is None or cmd.get("entity") not in (EntityKind.DEAL.value, EntityKind.LEAD.value):
        raise _Skip("nothing_to_update")
    crm = _crm(settings)
    if crm is None:
        raise _Skip("crm_not_configured")
    if not isinstance(crm, CrmAdmin):
        raise _Skip("crm_cannot_edit_fields")
    try:
        changed = await crm.update_fields(EntityRef(EntityKind(cmd["entity"]), str(bitrix_id)), fields)
    except ValueError as exc:
        raise _Skip(f"bad_fields:{str(exc)[:120]}") from None
    return ",".join(changed)


async def _perform(cmd: dict[str, Any], settings: Settings) -> str | None:
    action, params = cmd["action"], cmd.get("params") or {}
    if action == "marketing_email":
        return await _marketing_email(settings, params)
    if action == "marketing_signal":
        return await _marketing_signal(params, f"{cmd['workflow_id']}:{cmd['step_key']}")
    if action == "marketing_tag":  # custom flow "add tag" step
        await _marketing_tags(settings, params.get("email"), [str(t) for t in params.get("tags") or [] if t])
        return ",".join(str(t) for t in params.get("tags") or [])
    if action == "comment":  # custom flow "CRM note" step
        return await _flow_comment(settings, cmd)
    if action == "whatsapp":
        return await _flow_whatsapp(cmd)
    if action == "crm_move":  # custom flow "move to stage" step
        return await _flow_move(settings, cmd)
    if action == "crm_update":  # custom flow "update CRM fields" step
        return await _flow_update(settings, cmd)
    if action == "flow_skip":  # custom flow step that cannot run for this contact
        raise _Skip(str(params.get("reason") or "skipped"))
    raise ApplicationError(f"Unknown marketing action: {action}", type="CrmUnknownAction", non_retryable=True)


@activity.defn(name="crm_step")
async def marketing_step(cmd: dict) -> dict:
    """Run one guarded automation row. ``cmd``: workflow_id, step_key, action, params.
    Returns {"status": succeeded|skipped|already, "ref": ...}."""
    settings = _settings()
    workflow_id, step_key, action = cmd["workflow_id"], cmd["step_key"], cmd["action"]
    async with marketing_session() as session:
        done = await MarketingRepository(session).begin_step(workflow_id, step_key, action)
    if done is not None:
        return {"status": "already", "ref": done.get("provider_reference")}
    try:
        ref = await _perform(cmd, settings)
    except _Skip as skip:
        async with marketing_session() as session:
            await MarketingRepository(session).finish_step(workflow_id, step_key, status="skipped", detail=str(skip))
        return {"status": "skipped", "ref": None, "detail": str(skip)}
    except Exception as exc:
        async with marketing_session() as session:
            await MarketingRepository(session).finish_step(workflow_id, step_key, status="failed", error=str(exc)[:1000])
        raise
    async with marketing_session() as session:
        await MarketingRepository(session).finish_step(workflow_id, step_key, status="succeeded", provider_reference=ref)
    return {"status": "succeeded", "ref": ref}


@activity.defn
async def crm_marketing_gate(cmd: dict) -> dict:
    """May a marketing automation run its next row?

    ``cmd``: automation, email, email_key, lead_id?, row, action, capped.
    Returns ``{"stop": reason}``, ``{"wait_until": iso}`` (already got a marketing email today), or
    ``{"tags": [...], "intent": n}`` (go; tags pick the row's variant).
    """
    settings = _settings()
    automation = AUTOMATIONS.get(str(cmd["automation"]))
    if automation is None:
        return {"stop": "unknown_automation"}
    if not enabled(automation.key, automations_on(settings), settings.crm_marketing_automations):
        return {"stop": "automation_disabled"}
    now = datetime.now(timezone.utc)
    async with marketing_session() as session:
        repo = MarketingRepository(session)
        contact = await repo.get_marketing_contact(cmd["email_key"]) or {}
        intent = await repo.intent_score(cmd["email_key"], now - WINDOW)
    if _unsubscribed(contact):
        return {"stop": "unsubscribed"}
    tags = contact.get("tags") or []
    reason = stop_reason(automation, tags, intent)
    if reason is None and automation.lead_only:
        try:
            reason = await _crm_closed(settings, contact)
        except (CrmNotConfigured, CrmError):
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
async def crm_flow_gate(cmd: dict) -> dict:
    """May a custom flow run its next action / condition?

    ``cmd``: flow_id, email, email_key, lead_id?, trigger {exit_tags, exit_intent, require_lead}, capped.
    Returns ``{"stop": reason}``, ``{"wait_until": iso}`` (a capped email already went out today), or
    ``{"tags", "intent", "is_lead", "target": {entity, bitrix_id} | None}``.
    """
    from app.modules.marketing.application.flows import flows_on
    from app.modules.marketing.domain import flows
    from app.modules.marketing.infrastructure.flow_repository import FlowRepository

    settings = _settings()
    if not flows_on(settings):
        return {"stop": "flows_disabled"}
    now = datetime.now(timezone.utc)
    async with marketing_session() as session:
        status = await FlowRepository(session).status(str(cmd["flow_id"]))
        repo = MarketingRepository(session)
        contact = await repo.get_marketing_contact(cmd["email_key"]) or {}
        intent = await repo.intent_score(cmd["email_key"], now - WINDOW)
    if _unsubscribed(contact):
        return {"stop": "unsubscribed"}
    if status != "published":
        return {"stop": f"flow_{status or 'deleted'}"}
    lead_id = cmd.get("lead_id") or (str(contact["lead_id"]) if contact.get("lead_id") else None)
    trigger = cmd.get("trigger") or {}
    tags = contact.get("tags") or []
    reason = flows.stop_reason(trigger, tags, intent)
    if reason is None and trigger.get("require_lead"):
        try:
            reason = await _crm_closed(settings, contact)
        except (CrmNotConfigured, CrmError):
            reason = None
    if reason:
        return {"stop": reason}
    if cmd.get("capped"):
        last = contact.get("last_marketing_email_at")
        if last is not None:
            last = last if last.tzinfo else last.replace(tzinfo=timezone.utc)
            if _ksa_day(last) == _ksa_day(now):
                calendar = BusinessCalendar()
                tomorrow = (now.astimezone(calendar.tz) + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                return {"wait_until": calendar.next_open(tomorrow).isoformat()}
    ref = _crm_target(contact)
    target = {"entity": ref.kind.value, "bitrix_id": int(ref.id)} if ref else None
    return {"tags": tags, "intent": intent, "is_lead": lead_id is not None, "target": target}


@activity.defn
async def crm_marketing_run(cmd: dict) -> None:
    """Projection of a marketing run for the admin view (crm.marketing_runs)."""
    async with marketing_session() as session:
        await MarketingRepository(session).upsert_marketing_run(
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
    async with marketing_session() as session:
        return await MarketingAutomations(MarketingRepository(session), _settings()).start(
            str(cmd["automation"]), email=str(cmd["email"]), lead_id=cmd.get("lead_id")
        )


ACTIVITIES = [crm_flow_gate, crm_marketing_gate, crm_marketing_run, crm_start_marketing, marketing_step]

__all__ = ["ACTIVITIES"]
