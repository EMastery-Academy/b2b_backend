"""Outbox handlers for marketing's events. Idempotent: a redelivery is a no-op."""

from __future__ import annotations

import logging

from app.core.config import get_settings
from app.platform.events import IntegrationEvent

logger = logging.getLogger("app.crm.subscribers")


async def on_sales_signal(event: IntegrationEvent) -> None:
    """``marketing.sales_signal`` {signal, email, payload}: a task for the lead's rep (once a day)."""
    from app.modules.sales.application.signals import SalesSignalService
    from app.modules.sales.infrastructure.database import crm_session
    from app.modules.sales.infrastructure.repositories import CrmRepository

    settings = get_settings()
    if not settings.crm_enabled:
        logger.info("crm_signal_ignored_crm_disabled", extra={"signal": event.payload.get("signal")})
        return
    async with crm_session() as session:
        outcome = await SalesSignalService(CrmRepository(session), settings).handle(
            str(event.payload["signal"]), str(event.payload["email"]), dict(event.payload.get("payload") or {})
        )
    logger.info("crm_signal_outcome", extra={"signal": event.payload.get("signal"), "outcome": outcome})


async def on_unsubscribed(event: IntegrationEvent) -> None:
    """``marketing.unsubscribed`` {email}: journeys stop marketing emails and WhatsApp to them."""
    from app.modules.sales.domain.automation_matrix import Tag
    from app.modules.sales.infrastructure.database import crm_session
    from app.modules.sales.infrastructure.repositories import CrmRepository

    email = str(event.payload["email"]).strip()
    async with crm_session() as session:
        await CrmRepository(session).add_tag(
            subject_key=f"email:{email}", tag=Tag.UNSUBSCRIBED.value, lead_id=None, bitrix_lead_id=None,
            bitrix_deal_id=None, email=email, phone=None, matrix_row=None,
        )


async def on_whatsapp_requested(event: IntegrationEvent) -> None:
    """``marketing.whatsapp_requested`` {workflow_id, step_key, template, entity, bitrix_id, lead_id}:
    a custom flow's WhatsApp step. Sent like a journey's (approved template, consent, test
    recipients, send log, reply watch) and deduped by the flow's workflow id + step key, so a
    redelivered event never sends twice. Never raised back to the outbox: a failed send is
    recorded on the step and not retried (a timeout may already have delivered it)."""
    from app.modules.sales.workflows.activities import crm_step

    settings = get_settings()
    p = event.payload
    if not settings.crm_enabled:
        logger.info("crm_flow_whatsapp_ignored_crm_disabled", extra={"template": p.get("template")})
        return
    entity, bitrix_id = str(p.get("entity") or ""), int(p.get("bitrix_id") or 0)
    if entity not in ("lead", "deal") or bitrix_id <= 0 or not p.get("template"):
        logger.warning("crm_flow_whatsapp_bad_event", extra={"key": event.key})
        return
    cmd = {
        "workflow_id": str(p["workflow_id"]),
        "step_key": f"{p['step_key']}:whatsapp",
        "action": "whatsapp",
        "entity": entity,
        "bitrix_id": bitrix_id,
        "lead_id": p.get("lead_id"),
        "params": {"template": str(p["template"])},
    }
    try:
        outcome = await crm_step(cmd)
    except Exception as exc:  # noqa: BLE001 - recorded as a failed step by crm_step
        logger.warning("crm_flow_whatsapp_failed", extra={"key": event.key, "error": str(exc)[:200]})
        return
    logger.info("crm_flow_whatsapp", extra={"key": event.key, "status": outcome.get("status"),
                                            "detail": outcome.get("detail")})
