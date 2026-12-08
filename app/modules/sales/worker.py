#!/usr/bin/env python3
"""CRM worker: the lead/deal journeys (Temporal), the reconciliation loop and the
WhatsApp reply poller.

    python -m app.worker --modules crm       # inside the unified worker
    python -m app.modules.sales.worker         # alone, for local debugging
"""

from __future__ import annotations

import asyncio
import logging
from operator import attrgetter

from app.core.config import Settings, get_settings
from app.modules.integrations.infrastructure.bitrix.adapter import bitrix_ready
from app.modules.sales.workflows.activities import ACTIVITIES
from app.modules.sales.workflows.deal_workflow import DealJourneyWorkflow
from app.modules.sales.workflows.lead_workflow import LeadJourneyWorkflow
from app.modules.sales.workflows.marketing_workflow import MarketingAutomationWorkflow
from app.modules.sales.workflows.nurture_workflow import NurtureWorkflow
from app.modules.sales.workflows.sequence_workflow import HesitantSequenceWorkflow
from app.modules.sales.workflows.webinar_workflow import WebinarCampaignWorkflow
from app.modules.temporal.infrastructure.runtime import WorkerSpec, run_temporal_workers

logger = logging.getLogger("app.crm.worker")

SPEC = WorkerSpec(
    name="crm",
    task_queue=attrgetter("temporal_sales_task_queue"),
    workflows=[
        LeadJourneyWorkflow,
        DealJourneyWorkflow,
        NurtureWorkflow,
        WebinarCampaignWorkflow,
        HesitantSequenceWorkflow,
        MarketingAutomationWorkflow,
    ],
    activities=ACTIVITIES,
    max_concurrent_activities=4,  # Bitrix allows ~2 req/s per webhook
)


async def run_reconciler(settings: Settings, stop: asyncio.Event) -> None:
    """Every CRM_RECONCILE_INTERVAL_SECONDS: start stuck leads, retry failed events, poll Bitrix."""
    from app.modules.sales.application.services import CrmReconciler
    from app.modules.integrations.infrastructure.bitrix.adapter import get_crm_adapter
    from app.modules.sales.infrastructure.database import crm_session
    from app.modules.sales.infrastructure.repositories import CrmRepository
    from app.modules.sales.infrastructure.temporal import get_crm_starter

    logger.info("crm_reconciler_started")
    while not stop.is_set():
        current = get_settings()
        if current.crm_enabled and bitrix_ready(current):
            try:
                starter = await get_crm_starter(current)
                async with crm_session() as session:
                    reconciler = CrmReconciler(CrmRepository(session), get_crm_adapter(current), starter, current)
                    stats = await reconciler.run_once()
                if any(stats.values()):
                    logger.info("crm_reconcile_pass", extra=stats)
            except Exception:
                # A failed pass never stops the loop; the next pass retries.
                logger.exception("crm_reconcile_pass_failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=current.crm_reconcile_interval_seconds)
        except TimeoutError:
            pass
    logger.info("crm_reconciler_stopped")


async def run_whatsapp_poller(settings: Settings, stop: asyncio.Event) -> None:
    """Every CRM_WHATSAPP_POLL_SECONDS: read new messages of the contacts we messaged.

    Replaces a SendPulse webhook (the bot's only webhook belongs to another integration)."""
    from app.modules.sales.application.whatsapp import WhatsAppReplyPoller
    from app.modules.integrations.infrastructure.bitrix.adapter import get_crm_adapter
    from app.modules.sales.infrastructure.database import crm_session
    from app.modules.sales.infrastructure.repositories import CrmRepository
    from app.modules.integrations.infrastructure.sendpulse.client import get_sendpulse_client
    from app.modules.sales.infrastructure.temporal import get_crm_starter

    logger.info("crm_whatsapp_poller_started")
    while not stop.is_set():
        current = get_settings()
        ready = (
            current.crm_enabled
            and current.crm_whatsapp_enabled
            and bitrix_ready(current)
            and current.send_pulse_api_key
            and current.crm_sendpulse_bot_id
        )
        if ready:
            try:
                starter = await get_crm_starter(current)
                async with crm_session() as session:
                    poller = WhatsAppReplyPoller(
                        CrmRepository(session),
                        get_sendpulse_client(current),
                        get_crm_adapter(current),
                        starter,
                        current,
                    )
                    stats = await poller.run_once()
                if stats.get("replies") or stats.get("errors"):
                    logger.info("crm_whatsapp_poll_pass", extra=stats)
            except Exception:
                logger.exception("crm_whatsapp_poll_pass_failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=current.crm_whatsapp_poll_seconds)
        except TimeoutError:
            pass
    logger.info("crm_whatsapp_poller_stopped")


async def run_form_notifier(settings: Settings, stop: asyncio.Event) -> None:
    """Every minute: retry landing-page form notifications that failed (independent of CRM_ENABLED)."""
    from app.modules.sales.application.forms import FormNotifier
    from app.modules.sales.infrastructure.database import crm_session
    from app.modules.sales.infrastructure.repositories import CrmRepository
    from app.modules.messaging.application.services import NotificationService
    from app.modules.messaging.infrastructure.resend_adapter import ResendEmailSender

    logger.info("crm_form_notifier_started")
    while not stop.is_set():
        current = get_settings()
        try:
            async with crm_session() as session:
                notifier = FormNotifier(CrmRepository(session), NotificationService(ResendEmailSender(current)), current)
                stats = await notifier.retry_pending()
            if any(stats.values()):
                logger.info("crm_form_notify_pass", extra=stats)
        except Exception:
            logger.exception("crm_form_notify_pass_failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=60)
        except TimeoutError:
            pass
    logger.info("crm_form_notifier_stopped")


async def main() -> None:
    settings = get_settings()

    async def reconcile(stop: asyncio.Event) -> None:
        await run_reconciler(settings, stop)

    async def poll_whatsapp(stop: asyncio.Event) -> None:
        await run_whatsapp_poller(settings, stop)

    async def notify_forms(stop: asyncio.Event) -> None:
        await run_form_notifier(settings, stop)

    await run_temporal_workers([SPEC], settings=settings, background_tasks=[reconcile, poll_whatsapp, notify_forms])


if __name__ == "__main__":
    asyncio.run(main())
