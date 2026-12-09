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
