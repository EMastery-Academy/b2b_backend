"""Starts the backend marketing automations (domain/automations.py) and scores intent.

Called wherever a lifecycle event already happens (the journeys' tag step, the known-visitor
endpoint, landing page visits, tracked email clicks):

    record(email, tags, event)   mirror the contact's tags (the ones AC gets) + start automations
    signals(email, [codes])      first-party intent points; "high_intent" rep task at 50
                                 (a ``marketing.sales_signal`` event: sales creates the task);
                                 a lead back on /pricing starts A06

Best effort everywhere: a failure is logged and never fails the caller (a booking, a journey step).
A run whose Temporal start failed is kept as ``pending_start`` and retried by the reconciler.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import UTC, date, datetime
from typing import Any

from app.core.config import Settings
from app.modules.marketing.domain.intent import (
    ALERT_AT,
    ALERT_COOLDOWN,
    WINDOW,
    email_key,
    scored,
)
from app.modules.marketing.domain.automations import (
    AUTOMATIONS,
    automations_for,
    enabled,
    marketing_workflow_id,
)
from app.modules.marketing.application.signals import publish_sales_signal
from app.modules.marketing.infrastructure.repositories import MarketingRepository
from app.platform.calendar import BusinessCalendar

logger = logging.getLogger("app.marketing.automations")

# Behaviour flags are cumulative on the page (the landing re-sends all of them), so each counts once
# per contact: stored on this fixed day. Page visits count once per KSA day.
ONCE = date(2000, 1, 1)


def automations_on(settings: Settings) -> bool:
    return bool(getattr(settings, "crm_enabled", False) and getattr(settings, "crm_marketing_automations_enabled", False))


class MarketingAutomations:
    def __init__(self, repo: MarketingRepository, settings: Settings, starter=None, signal_publisher=None) -> None:
        self._repo = repo
        self._settings = settings
        self._starter = starter  # MarketingStarter; resolved lazily
        self._publish_signal = signal_publisher or publish_sales_signal  # injected by tests
        self._flow_dispatcher = None  # FlowDispatcher, when custom flows are on

    # ------------------------------------------------------------------ events

    async def record(
        self,
        *,
        email: str | None,
        tags: Iterable[str],
        event: str | None = None,
        full_name: str | None = None,
        company: str | None = None,
        lead_id: str | None = None,
        fields: dict[str, Any] | None = None,
    ) -> list[str]:
        """Mirror tags; start the automations ``event`` routes to. Returns the started workflow ids."""
        if not email or not automations_on(self._settings):
            return []
        key = email_key(email)
        tags = list(tags)
        previous = await self._previous_tags(key, tags)
        all_tags = await self._repo.upsert_marketing_contact(
            email_key=key, email=email, tags=tags, full_name=full_name, company=company,
            lead_id=lead_id, fields=fields,
        )
        if previous is not None:
            added = [t for t in all_tags if t not in previous]
            await self._flows_occurred(
                email, [*([("event", event)] if event else []), *(("tag_added", t) for t in added)], all_tags, lead_id,
            )
        if not event:
            return []
        started = []
        for automation in automations_for(event, all_tags):
            workflow_id = await self.start(automation, email=email, lead_id=lead_id)
            if workflow_id:
                started.append(workflow_id)
        return started

    async def start(
        self, automation: str, *, email: str, lead_id: str | None = None, ref: str | None = None,
        anchor: datetime | None = None,
    ) -> str | None:
        settings = self._settings
        spec = AUTOMATIONS.get(automation)
        if spec is None or not enabled(automation, automations_on(settings), settings.crm_marketing_automations):
            return None
        if spec.lead_only and not lead_id:
            contact = await self._repo.get_marketing_contact(email_key(email))
            lead_id = str(contact["lead_id"]) if contact and contact.get("lead_id") else None
            if not lead_id:
                return None
        key = email_key(email)
        if spec.per_month and ref is None:
            ref = datetime.now(UTC).astimezone(BusinessCalendar().tz).strftime("%Y%m")
        workflow_id = marketing_workflow_id(automation, key, ref)
        payload = {
            "automation": automation,
            "email": email,
            "email_key": key,
            "lead_id": lead_id,
            "anchor": (anchor or datetime.now(UTC)).isoformat(),
            "time_scale": float(settings.crm_time_scale or 1.0),
            "ref": ref,
        }
        try:
            starter = self._starter
            if starter is None:
                from app.modules.marketing.infrastructure.temporal import get_marketing_starter

                starter = self._starter = await get_marketing_starter(settings)
            await starter.start_marketing(workflow_id, payload)
        except Exception as exc:  # noqa: BLE001 - kept for the reconciler
            logger.warning("crm_marketing_start_failed", extra={"automation": automation, "error": str(exc)[:200]})
            await self._repo.upsert_marketing_run(
                workflow_id, automation=automation, email_key=key, lead_id=lead_id, status="pending_start",
                detail=f"ref={ref}" if ref else None,
            )
            return None
        await self._repo.upsert_marketing_run(workflow_id, automation=automation, email_key=key, lead_id=lead_id)
        logger.info("crm_marketing_started", extra={"automation": automation, "workflow_id": workflow_id})
        return workflow_id

    # ------------------------------------------------------------------ custom flows

    def _dispatcher(self):
        from app.modules.marketing.application.flows import FlowDispatcher, flows_on

        if not flows_on(self._settings):
            return None
        if self._flow_dispatcher is None:
            self._flow_dispatcher = FlowDispatcher(self._repo, self._settings, self._starter)
        return self._flow_dispatcher

    async def _previous_tags(self, key: str, tags: list[str]) -> list[str] | None:
        """The contact's tags before this update, when a published flow could care (else None)."""
        dispatcher = self._dispatcher()
        if dispatcher is None:
            return None
        try:
            if not await dispatcher.live() and not await dispatcher._flows.running_for(key):
                return None
            contact = await self._repo.get_marketing_contact(key)
        except Exception as exc:  # noqa: BLE001 - never fails the caller
            logger.warning("crm_flow_lookup_failed", extra={"error": str(exc)[:200]})
            return None
        return list((contact or {}).get("tags") or [])

    async def _flows_occurred(self, email: str, occurrences: list, tags: list[str], lead_id: str | None) -> None:
        dispatcher = self._dispatcher()
        if dispatcher is None or not occurrences:
            return
        if lead_id is None:
            contact = await self._repo.get_marketing_contact(email_key(email))
            lead_id = str(contact["lead_id"]) if contact and contact.get("lead_id") else None
        await dispatcher.occurred(email=email, occurrences=occurrences, tags=tags, lead_id=lead_id)

    # ------------------------------------------------------------------ intent

    async def signals(
        self, *, email: str | None, codes: Iterable[str], daily: Iterable[str] = (), detail: str | None = None
    ) -> int | None:
        """Score ``codes`` (once per contact) and ``daily`` (once per KSA day); returns the score.

        Only contacts we already know (a lead, a known visitor, an invitee) are scored."""
        if not email or not automations_on(self._settings):
            return None
        key = email_key(email)
        contact = await self._repo.get_marketing_contact(key)
        if contact is None:
            return None
        now = datetime.now(UTC)
        today = now.astimezone(BusinessCalendar().tz).date()
        new = []
        for code, points in scored(codes):
            if await self._repo.record_signal(email_key=key, signal=code, points=points, ksa_day=ONCE, detail=detail):
                new.append(code)
        for code, points in scored(daily):
            if await self._repo.record_signal(email_key=key, signal=code, points=points, ksa_day=today, detail=detail):
                new.append(code)
        score = await self._repo.intent_score(key, now - WINDOW)
        if new:
            logger.info("crm_intent_signals", extra={"new": ",".join(new), "score": score})
        tags = contact.get("tags") or []
        lead_id = str(contact["lead_id"]) if contact.get("lead_id") else None
        if "visited_pricing" in new and lead_id:
            for automation in automations_for("pricing_visit", tags):
                await self.start(automation, email=email, lead_id=lead_id)
        await self._flows_occurred(
            email,
            [
                *(("signal", code) for code in new),
                *([("event", "pricing_visit")] if "visited_pricing" in new and lead_id else []),
                ("intent", score),
            ],
            tags,
            lead_id,
        )
        await self._maybe_alert(contact, email, score, now)
        return score

    async def _maybe_alert(self, contact: dict[str, Any], email: str, score: int, now: datetime) -> None:
        """SALES-01: a lead at ALERT_AT points gets a "high intent" task (once per 30 days)."""
        if score < ALERT_AT or not contact.get("lead_id"):
            return
        alerted = contact.get("intent_alerted_at")
        if alerted is not None:
            alerted = alerted if alerted.tzinfo else alerted.replace(tzinfo=UTC)
            if now - alerted < ALERT_COOLDOWN:
                return
        if set(contact.get("tags") or []) & {"stage:customer", "flag:duplicate"}:
            return
        # Sales creates the task (deduped per signal, lead and day); the alert is marked once the
        # signal is queued, so the 30-day cooldown starts with the request.
        await self._publish_signal(
            "high_intent", email, {"score": score, "source": "backend_intent"},
            key=f"intent:{contact['email_key']}:{now:%Y-%m-%d}",
        )
        await self._repo.mark_intent_alert(contact["email_key"], now)
        logger.info("crm_intent_alert", extra={"score": score})


async def retry_pending_starts(repo: MarketingRepository, settings: Settings, starter, *, limit: int = 50) -> int:
    """Reconciler: start marketing runs whose first start failed (Temporal was unreachable)."""
    if not automations_on(settings):
        return 0
    rows = await repo.list_marketing_runs(status="pending_start", limit=limit)
    started = 0
    service = MarketingAutomations(repo, settings, starter)
    for row in rows:
        if not row.get("email"):
            continue
        detail = str(row.get("detail") or "")
        ref = detail[4:] if detail.startswith("ref=") else None
        started_at = row.get("started_at")
        anchor = (started_at if started_at.tzinfo else started_at.replace(tzinfo=UTC)) if started_at else None
        if await service.start(
            row["automation"], email=row["email"], lead_id=str(row["lead_id"]) if row.get("lead_id") else None,
            ref=ref, anchor=anchor,
        ):
            started += 1
    return started


__all__ = ["MarketingAutomations", "automations_on", "retry_pending_starts"]
