"""Starts custom flows (domain/flows.py) and delivers the events their runs wait for.

``MarketingAutomations`` calls ``FlowDispatcher.occurred`` wherever the built-in automations already
react (a lifecycle event, tags added to the marketing contact, a first-party intent signal, the
score). The dispatcher:

    1. signals the contact's running flow runs, so a ``wait_event`` step can move on;
    2. starts every published flow whose trigger matches, once per contact (or once a month),
       within the flow's daily cap.

Best effort everywhere: a failure is logged and never fails the caller. A run whose Temporal start
failed is kept as ``pending_start`` and retried by the reconciler (``retry_pending_flow_starts``).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from typing import Any

from app.core.config import Settings
from app.modules.marketing.domain import flows
from app.modules.marketing.domain.intent import email_key as make_email_key
from app.modules.marketing.infrastructure.flow_repository import FlowRepository
from app.modules.marketing.infrastructure.repositories import MarketingRepository
from app.platform.calendar import BusinessCalendar

logger = logging.getLogger("app.marketing.flows")

LIVE_TTL_SECONDS = 30.0
_live_cache: dict[str, Any] = {"at": 0.0, "flows": None}


def flows_on(settings: Settings) -> bool:
    return bool(
        getattr(settings, "crm_enabled", False)
        and getattr(settings, "crm_marketing_automations_enabled", False)
        and getattr(settings, "crm_flows_enabled", True)
    )


# What sales offers the builder (rep task titles, WhatsApp templates). Marketing may not import
# sales, so the composition root (app/api/v1/router.py) registers them, like the email catalog.
_sales_catalog: dict[str, Callable[[], list[dict[str, Any]]]] = {}


def register_sales_catalog(
    *, rep_tasks: Callable[[], list[dict[str, Any]]], whatsapp: Callable[[], list[dict[str, Any]]],
    stages: Callable[[], Any] | None = None,
) -> None:
    """``rep_tasks``: ``[{key, title}]``; ``whatsapp``: ``[{key, category}]``; ``stages``: an async
    callable returning ``[{key: "lead:<id>"|"deal:<id>", name, entity, pipeline}]`` (the CRM stage map)."""
    _sales_catalog["rep_tasks"] = rep_tasks
    _sales_catalog["whatsapp"] = whatsapp
    if stages is not None:
        _sales_catalog["stages"] = stages


async def sales_stages() -> list[dict[str, Any]] | None:
    """The synced CRM stages, or None when sales registered none (validation then skips the check)."""
    source = _sales_catalog.get("stages")
    if source is None:
        return None
    try:
        return list(await source())
    except Exception as exc:  # noqa: BLE001 - a read problem must not block saving a draft
        logger.warning("crm_flow_stage_catalog_failed", extra={"error": str(exc)[:200]})
        return None


def sales_rep_tasks() -> list[dict[str, Any]] | None:
    source = _sales_catalog.get("rep_tasks")
    return source() if source else None


def sales_whatsapp_templates() -> list[dict[str, Any]] | None:
    """None when nothing was registered (validation then skips the WhatsApp key check)."""
    source = _sales_catalog.get("whatsapp")
    return source() if source else None


def forget_live_flows() -> None:
    """Drop this process's cached list of published flows (after a publish / pause)."""
    _live_cache["at"] = 0.0
    _live_cache["flows"] = None


class FlowDispatcher:
    def __init__(self, repo: MarketingRepository, settings: Settings, starter=None, flow_repo: FlowRepository | None = None) -> None:
        self._repo = repo
        self._settings = settings
        self._starter = starter
        self._flows = flow_repo or FlowRepository(getattr(repo, "_session", None))  # same unit of work

    async def live(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        if _live_cache["flows"] is None or now - float(_live_cache["at"]) > LIVE_TTL_SECONDS:
            _live_cache["flows"] = await self._flows.live()
            _live_cache["at"] = now
        return list(_live_cache["flows"] or [])

    async def _get_starter(self):
        if self._starter is None:
            from app.modules.marketing.infrastructure.temporal import get_marketing_starter

            self._starter = await get_marketing_starter(self._settings)
        return self._starter

    async def occurred(
        self,
        *,
        email: str,
        occurrences: Iterable[tuple[str, Any]],
        tags: Iterable[str],
        lead_id: str | None = None,
    ) -> list[str]:
        """``occurrences``: (on, value) pairs such as ("event", "deal_won"), ("tag_added", "pain:x").

        Returns the workflow ids started."""
        happened = [(on, value) for on, value in occurrences if on and value not in (None, "")]
        if not happened or not flows_on(self._settings):
            return []
        key = make_email_key(email)
        tagset = list(tags)
        started: list[str] = []
        try:
            await self._deliver(key, happened)
            live = await self.live()
            if not live:
                return []
            is_lead = bool(lead_id)
            for flow in live:
                trigger = flows.trigger_props(flow["graph"])
                if any(flows.matches(trigger, on, value, tagset, is_lead=is_lead) for on, value in happened):
                    workflow_id = await self.start(flow, email=email, lead_id=lead_id)
                    if workflow_id:
                        started.append(workflow_id)
        except Exception as exc:  # noqa: BLE001 - never fails the caller
            logger.warning("crm_flow_dispatch_failed", extra={"error": str(exc)[:200]})
        return started

    async def _deliver(self, key: str, happened: list[tuple[str, Any]]) -> None:
        happened = [(on, value) for on, value in happened if on in flows.WAIT_ON]
        running = await self._flows.running_for(key) if happened else []
        if not running:
            return
        starter = await self._get_starter()
        for workflow_id in running:
            for on, value in happened:
                await starter.signal_flow(workflow_id, {"on": on, "value": value})

    async def start(
        self, flow: dict[str, Any], *, email: str, lead_id: str | None = None, anchor: datetime | None = None,
        ref: str | None = None,
    ) -> str | None:
        flow_id = str(flow["flow_id"])
        trigger = flows.trigger_props(flow["graph"])
        key = make_email_key(email)
        calendar = BusinessCalendar()
        now = datetime.now(UTC)
        if trigger.get("reentry") == "monthly" and ref is None:
            ref = now.astimezone(calendar.tz).strftime("%Y%m")
        day_start = now.astimezone(calendar.tz).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)
        cap = int(flow.get("daily_cap") or flows.DEFAULT_DAILY_CAP)
        if await self._flows.starts_since(flow_id, day_start) >= cap:
            logger.warning("crm_flow_daily_cap", extra={"flow": flow_id, "cap": cap})
            return None
        workflow_id = flows.flow_workflow_id(flow_id, key, ref)
        spec = {
            "flow_id": flow_id,
            "version": int(flow["version"]),
            "graph": flow["graph"],
            "email": email,
            "email_key": key,
            "lead_id": lead_id,
            "anchor": (anchor or now).isoformat(),
            "time_scale": float(self._settings.crm_time_scale or 1.0),
        }
        automation = flows.run_automation(flow_id)
        existing = await self._repo.list_marketing_runs(automation=automation, email_key=key, limit=5)
        if any(r.get("workflow_id") == workflow_id for r in existing):
            return None  # this contact already went through (or is in) this flow
        try:
            await (await self._get_starter()).start_flow(workflow_id, spec)
        except Exception as exc:  # noqa: BLE001 - kept for the reconciler
            logger.warning("crm_flow_start_failed", extra={"flow": flow_id, "error": str(exc)[:200]})
            await self._repo.upsert_marketing_run(
                workflow_id, automation=automation, email_key=key, lead_id=lead_id, status="pending_start",
                detail=f"ref={ref}" if ref else None,
            )
            return None
        await self._repo.upsert_marketing_run(workflow_id, automation=automation, email_key=key, lead_id=lead_id)
        logger.info("crm_flow_started", extra={"flow": flow_id, "workflow_id": workflow_id})
        return workflow_id


async def retry_pending_flow_starts(repo: MarketingRepository, settings: Settings, starter, *, limit: int = 50) -> int:
    """Reconciler: start flow runs whose first start failed (Temporal was unreachable)."""
    if not flows_on(settings):
        return 0
    rows = [r for r in await repo.list_marketing_runs(status="pending_start", limit=limit) if str(r.get("automation", "")).startswith("flow:")]
    if not rows:
        return 0
    dispatcher = FlowDispatcher(repo, settings, starter)
    live = {f["flow_id"]: f for f in await dispatcher.live()}
    started = 0
    for row in rows:
        flow = live.get(str(row["automation"])[5:])
        if flow is None or not row.get("email"):
            continue
        detail = str(row.get("detail") or "")
        ref = detail[4:] if detail.startswith("ref=") else None
        # Same workflow id as the failed start: drop the pending row's guard by starting directly.
        workflow_id = flows.flow_workflow_id(flow["flow_id"], str(row["email_key"]), ref)
        spec = {
            "flow_id": flow["flow_id"], "version": flow["version"], "graph": flow["graph"], "email": row["email"],
            "email_key": row["email_key"], "lead_id": str(row["lead_id"]) if row.get("lead_id") else None,
            "anchor": datetime.now(UTC).isoformat(), "time_scale": float(settings.crm_time_scale or 1.0),
        }
        try:
            await starter.start_flow(workflow_id, spec)
        except Exception as exc:  # noqa: BLE001
            logger.warning("crm_flow_retry_failed", extra={"error": str(exc)[:200]})
            continue
        await repo.upsert_marketing_run(workflow_id, automation=row["automation"], email_key=row["email_key"], lead_id=spec["lead_id"])
        started += 1
    return started


__all__ = [
    "FlowDispatcher",
    "flows_on",
    "forget_live_flows",
    "register_sales_catalog",
    "sales_stages",
    "retry_pending_flow_starts",
    "sales_rep_tasks",
    "sales_whatsapp_templates",
]
