#!/usr/bin/env python3
"""Marketing worker: the backend marketing automations (Temporal, queue
TEMPORAL_MARKETING_TASK_QUEUE) and the loop that retries automation starts that failed.

    python -m app.worker --modules marketing     # inside the unified worker
"""

from __future__ import annotations

import asyncio
import logging
from operator import attrgetter

from app.core.config import Settings, get_settings
from app.modules.marketing.workflows.activities import ACTIVITIES
from app.modules.marketing.workflows.marketing_workflow import MarketingAutomationWorkflow
from app.modules.temporal.infrastructure.runtime import WorkerSpec

logger = logging.getLogger("app.marketing.worker")

SPEC = WorkerSpec(
    name="marketing",
    task_queue=attrgetter("temporal_marketing_task_queue"),
    workflows=[MarketingAutomationWorkflow],
    activities=ACTIVITIES,
    max_concurrent_activities=4,
)


async def run_marketing_reconciler(settings: Settings, stop: asyncio.Event) -> None:
    """Every CRM_RECONCILE_INTERVAL_SECONDS: start the automation runs whose first start failed."""
    from app.modules.marketing.application.automations import automations_on, retry_pending_starts
    from app.modules.marketing.infrastructure.database import marketing_session
    from app.modules.marketing.infrastructure.repositories import MarketingRepository
    from app.modules.marketing.infrastructure.temporal import get_marketing_starter

    logger.info("marketing_reconciler_started")
    while not stop.is_set():
        current = get_settings()
        if automations_on(current):
            try:
                starter = await get_marketing_starter(current)
                async with marketing_session() as session:
                    started = await retry_pending_starts(MarketingRepository(session), current, starter)
                if started:
                    logger.info("marketing_reconcile_pass", extra={"started": started})
            except Exception:
                logger.exception("marketing_reconcile_pass_failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=current.crm_reconcile_interval_seconds)
        except TimeoutError:
            pass
    logger.info("marketing_reconciler_stopped")
