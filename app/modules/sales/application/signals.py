"""Marketing -> sales: a ``marketing.sales_signal`` becomes a task for the lead's rep.

Sources (marketing/application/signals.py): ActiveCampaign automations (SALES-01 high intent,
B2B-03 cold proposal, B2B-05 / ENG-02 re-engaged), the backend intent score and automation rows
(A06 pricing_return, A08 onboarding handover). The task goes on the deal, else the lead (a
timeline comment when the CRM endpoint has no task scope).

At most one task per signal, lead and day (crm.inbound_events dedupe key, source
``activecampaign``, kept from the B2C backend). Contacts that are not Sales Academy leads are ignored.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.config import Settings
from app.modules.sales.domain.signals import SALES_SIGNALS
from app.modules.sales.infrastructure.repositories import CrmRepository

logger = logging.getLogger("app.crm.signals")


class SalesSignalService:
    def __init__(self, repo: CrmRepository, settings: Settings, perform=None) -> None:
        self._repo = repo
        self._settings = settings
        self._perform = perform  # activities._perform; injected by tests

    async def handle(self, signal: str, email: str, payload: dict[str, Any]) -> str:
        spec = SALES_SIGNALS.get(signal)
        if spec is None:
            return "unknown_signal"
        lead = await self._repo.find_lead_by_email(email)
        if lead is None:
            return "unknown_contact"
        if lead.get("bitrix_deal_id"):
            entity, bitrix_id = "deal", int(lead["bitrix_deal_id"])
        elif lead.get("bitrix_lead_id"):
            entity, bitrix_id = "lead", int(lead["bitrix_lead_id"])
        else:
            return "not_in_bitrix"
        now = datetime.now(UTC)
        event_id = await self._repo.record_event(
            source="activecampaign",
            event_type=signal,
            entity_type=entity,
            entity_id=bitrix_id,
            dedupe_key=f"ac:{signal}:{lead['lead_id']}:{now:%Y-%m-%d}",
            payload={k: v for k, v in payload.items() if not str(k).startswith("token")},
        )
        if event_id is None:
            return "duplicate"
        perform = self._perform
        if perform is None:
            from app.modules.sales.workflows.activities import _perform as perform
        try:
            ref = await perform(
                {
                    "action": "task",
                    "entity": entity,
                    "bitrix_id": bitrix_id,
                    "lead_id": str(lead["lead_id"]),
                    "params": {
                        "title": spec.title,
                        "description": spec.description,
                        "deadline": (now + timedelta(hours=spec.due_hours)).isoformat(),
                    },
                },
                self._settings,
            )
        except Exception as exc:  # noqa: BLE001 - recorded on the event row for the admin view
            await self._repo.mark_event(event_id, "failed", str(exc)[:500])
            logger.warning("crm_ac_signal_failed", extra={"signal": signal, "error": str(exc)[:200]})
            return "failed"
        await self._repo.mark_event(event_id, "signalled")
        logger.info("crm_ac_signal", extra={"signal": signal, "entity": entity, "ref": str(ref)[:80]})
        return "task_created"
