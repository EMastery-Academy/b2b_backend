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
from app.modules.integrations.infrastructure.registry import crm_ready
from app.modules.sales.workflows.activities import ACTIVITIES
from app.modules.sales.workflows.deal_workflow import DealJourneyWorkflow
from app.modules.sales.workflows.email_campaign_workflow import EmailCampaignWorkflow
from app.modules.sales.workflows.journey_flow_workflow import JourneyFlowWorkflow
from app.modules.sales.workflows.lead_workflow import LeadJourneyWorkflow
from app.modules.sales.workflows.meeting_notice_workflow import MeetingNoticeWorkflow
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
        EmailCampaignWorkflow,
        HesitantSequenceWorkflow,
        MeetingNoticeWorkflow,
        JourneyFlowWorkflow,
    ],
    activities=ACTIVITIES,
    max_concurrent_activities=4,  # the CRM is rate limited (Bitrix: ~2 req/s per webhook)
)


async def run_reconciler(settings: Settings, stop: asyncio.Event) -> None:
    """Every CRM_RECONCILE_INTERVAL_SECONDS: start stuck leads, retry failed events, poll the CRM."""
    from app.modules.sales.application.services import CrmReconciler
    from app.modules.integrations.infrastructure.registry import get_crm_provider
    from app.modules.sales.infrastructure.database import crm_session
    from app.modules.sales.infrastructure.repositories import CrmRepository
    from app.modules.sales.infrastructure.temporal import get_crm_starter

    logger.info("crm_reconciler_started")
    while not stop.is_set():
        current = get_settings()
        if current.crm_enabled and crm_ready(current):
            try:
                starter = await get_crm_starter(current)
                async with crm_session() as session:
                    reconciler = CrmReconciler(CrmRepository(session), get_crm_provider(current), starter, current)
                    stats = await reconciler.run_once()
                if any(stats.values()):
                    logger.info("crm_reconcile_pass", extra=stats)
                await reconcile_meetings(current, starter)
            except Exception:
                # A failed pass never stops the loop; the next pass retries.
                logger.exception("crm_reconcile_pass_failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=current.crm_reconcile_interval_seconds)
        except TimeoutError:
            pass
    logger.info("crm_reconciler_stopped")


async def reconcile_meetings(settings: Settings, starter) -> None:  # noqa: ANN001
    """Upcoming meetings: CRM date and calendar event stay equal, whichever side was edited."""
    from app.core.errors import IntegrationUnavailableError
    from app.modules.integrations.infrastructure.registry import get_crm_provider, get_meeting_calendar
    from app.modules.sales.application.meetings import MeetingService
    from app.modules.sales.infrastructure.database import crm_session
    from app.modules.sales.infrastructure.meeting_repository import MeetingRepository
    from app.modules.sales.infrastructure.repositories import CrmRepository

    try:
        calendar = get_meeting_calendar(settings)
    except IntegrationUnavailableError:
        return  # switched off or not configured yet
    async with crm_session() as session:
        stats = await MeetingService(MeetingRepository(session), CrmRepository(session), get_crm_provider(settings),
                                     calendar, starter, settings).reconcile()
    if any(value for key, value in stats.items() if key != "checked"):
        logger.info("crm_meetings_reconcile_pass", extra=stats)


async def run_whatsapp_poller(settings: Settings, stop: asyncio.Event) -> None:
    """Every CRM_WHATSAPP_POLL_SECONDS: read new messages of the contacts we messaged.

    Replaces a SendPulse webhook (the bot's only webhook belongs to another integration)."""
    from app.modules.sales.application.whatsapp import WhatsAppReplyPoller
    from app.modules.integrations.infrastructure.registry import get_crm_provider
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
            and crm_ready(current)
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
                        get_crm_provider(current),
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


async def run_b2c_mirror(settings: Settings, stop: asyncio.Event) -> None:
    """Until the cutover: every CRM_B2C_MIRROR_INTERVAL_SECONDS, copy B2C's Sales Academy rows here
    (read-only for the dashboard). Stops by itself once CRM_ENABLED is on."""
    from app.modules.sales.infrastructure.b2c_mirror import mirror_configured, mirror_once
    from app.modules.sales.infrastructure.database import crm_session, mirror_source_session

    logger.info("crm_b2c_mirror_started")
    last: dict[str, int] | None = None
    while not stop.is_set():
        current = get_settings()
        if mirror_configured(current) and not current.crm_enabled:
            try:
                async with crm_session() as session:
                    if current.crm_b2c_mirror_url:
                        async with mirror_source_session(current.crm_b2c_mirror_url) as source:
                            counts = await mirror_once(session, source=source)
                    else:
                        counts = await mirror_once(session, current.crm_b2c_mirror_database)
                if counts != last:
                    logger.info("crm_b2c_mirror_pass", extra={"rows": counts})
                    last = counts
            except Exception:
                logger.exception("crm_b2c_mirror_pass_failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=max(30, current.crm_b2c_mirror_interval_seconds))
        except TimeoutError:
            pass
    logger.info("crm_b2c_mirror_stopped")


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


async def run_assessment_deliveries(settings: Settings, stop: asyncio.Event) -> None:
    """Every minute: finished assessments whose lead or result email is still missing."""
    from app.modules.sales.application.assessments import EMAIL_ATTEMPTS, assessments_on
    from app.modules.sales.infrastructure.assessment_repository import AssessmentRepository
    from app.modules.sales.infrastructure.database import crm_session
    from app.modules.sales.presentation.assessments_router import deliver_response

    logger.info("crm_assessment_deliveries_started")
    while not stop.is_set():
        current = get_settings()
        try:
            if assessments_on(current):
                async with crm_session() as session:
                    pending = await AssessmentRepository(session).undelivered(max_attempts=EMAIL_ATTEMPTS)
                for response_id in pending:
                    try:
                        await deliver_response(response_id, current)
                    except Exception:  # one bad row never holds back the others
                        logger.exception("crm_assessment_delivery_failed", extra={"response_id": response_id})
        except Exception:
            logger.exception("crm_assessment_delivery_pass_failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=60)
        except TimeoutError:
            pass
    logger.info("crm_assessment_deliveries_stopped")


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
