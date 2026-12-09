"""One backend marketing automation (domain/automations.py) for one contact.

``MarketingAutomationWorkflow`` replaces an ActiveCampaign automation: it sleeps until each row is
due (anchor + offset, moved into the KSA sending window), asks ``crm_marketing_gate`` whether the
contact may still get it (unsubscribed, booked, became a customer, duplicate, intent goal reached,
automation switched off → stop; already got a marketing email today → wait for tomorrow), then runs
the row through ``crm_step`` (marketing's step guard; activity name kept from B2C), idempotent per
workflow id + step key, so a retry never sends twice.

A run that reaches its end may start the next automation (A03 warm → A04 exploring).
Id: ``crm-mkt-{automation}-{email key}[-{ref}]``; started by ``MarketingAutomations.start``.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from app.modules.marketing.domain.automations import (
        AUTOMATIONS,
        Action,
        variants,
    )
    from app.modules.marketing.workflows.activities import (
        crm_marketing_gate,
        crm_marketing_run,
        crm_start_marketing,
    )
    from app.modules.marketing.workflows.activities import marketing_step as crm_step
    from app.platform.calendar import BusinessCalendar, scaled

GATE_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    backoff_coefficient=2,
    maximum_interval=timedelta(minutes=5),
    maximum_attempts=0,  # DB / Bitrix outage: the automation just waits
)
STEP_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=10),
    backoff_coefficient=2,
    maximum_interval=timedelta(minutes=10),
    maximum_attempts=6,
    non_retryable_error_types=["CrmNotConfigured", "CrmUnknownAction", "NotificationConfigError"],
)
MAX_DEFERRALS = 5  # "one marketing email a day" never pushes a row more than a few days


@workflow.defn
class MarketingAutomationWorkflow:
    def __init__(self) -> None:
        self._cancelled = False
        self._done: list[str] = []
        self._stopped: str | None = None
        self._next: str | None = None

    @workflow.signal
    async def cancel(self) -> None:
        self._cancelled = True

    @workflow.query
    def state(self) -> dict:
        return {"done": list(self._done), "stopped": self._stopped, "next": self._next}

    @workflow.run
    async def run(self, spec: dict) -> str:
        """``spec``: automation, email, email_key, lead_id?, anchor (iso), time_scale, ref?."""
        automation = AUTOMATIONS[str(spec["automation"])]
        anchor = datetime.fromisoformat(spec["anchor"])
        scale = float(spec.get("time_scale") or 1.0)
        calendar = BusinessCalendar()

        for row in automation.rows:
            due = anchor + scaled(row.offset, scale) if scale > 1 else calendar.next_open(anchor + row.offset)
            self._next = row.key
            if not await self._sleep_until(due):
                return await self._finish(spec, "cancelled")
            gate: dict = {}
            for _ in range(MAX_DEFERRALS + 1):
                gate = await workflow.execute_activity(
                    crm_marketing_gate,
                    {
                        "automation": automation.key,
                        "email": spec["email"],
                        "email_key": spec["email_key"],
                        "lead_id": spec.get("lead_id"),
                        "row": row.key,
                        "action": row.action.value,
                        "capped": row.action == Action.EMAIL and row.capped,
                    },
                    start_to_close_timeout=timedelta(minutes=1),
                    retry_policy=GATE_RETRY,
                )
                if gate.get("stop"):
                    return await self._finish(spec, str(gate["stop"]))
                wait_until = gate.get("wait_until")
                if not wait_until:
                    break
                later = datetime.fromisoformat(wait_until)
                if scale > 1:
                    later = workflow.now() + scaled(later - workflow.now(), scale)
                if not await self._sleep_until(later):
                    return await self._finish(spec, "cancelled")
            await self._run_row(spec, automation.key, row, gate.get("tags") or [])
            self._done.append(row.key)

        if automation.then:
            self._next = automation.then
            try:
                await workflow.execute_activity(
                    crm_start_marketing,
                    {"automation": automation.then, "email": spec["email"], "lead_id": spec.get("lead_id")},
                    start_to_close_timeout=timedelta(minutes=1),
                    retry_policy=STEP_RETRY,
                )
            except ActivityError:
                workflow.logger.exception("crm marketing handover failed", extra={"then": automation.then})
        return await self._finish(spec, None)

    # ------------------------------------------------------------------ helpers

    async def _run_row(self, spec: dict, automation: str, row, tags: list[str]) -> None:
        params = {
            "automation": automation,
            "row": row.key,
            "email": spec["email"],
            "email_key": spec["email_key"],
            "lead_id": spec.get("lead_id"),
        }
        if row.action == Action.EMAIL:
            params["templates"] = variants(row, tags)
            params["capped"] = row.capped
            action = "marketing_email"
        else:
            params["signal"] = row.message
            action = "marketing_signal"
        try:
            await workflow.execute_activity(
                crm_step,
                {
                    "workflow_id": workflow.info().workflow_id,
                    "step_key": f"{automation}:{row.key}",
                    "action": action,
                    "entity": "contact",
                    "bitrix_id": 0,
                    "lead_id": spec.get("lead_id"),
                    "params": params,
                },
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=STEP_RETRY,
            )
        except ActivityError:
            workflow.logger.exception("crm marketing step failed", extra={"row": row.key})

    async def _finish(self, spec: dict, reason: str | None) -> str:
        self._stopped = reason
        status = "completed" if reason is None else "cancelled" if reason == "cancelled" else "stopped"
        try:
            await workflow.execute_activity(
                crm_marketing_run,
                {
                    "workflow_id": workflow.info().workflow_id,
                    "automation": spec["automation"],
                    "email_key": spec["email_key"],
                    "lead_id": spec.get("lead_id"),
                    "status": status,
                    "step": self._done[-1] if self._done else None,
                    "detail": reason,
                },
                start_to_close_timeout=timedelta(minutes=1),
                retry_policy=STEP_RETRY,
            )
        except ActivityError:
            workflow.logger.exception("crm marketing run projection failed")
        return "completed" if reason is None else f"stopped:{reason}"

    async def _sleep_until(self, due: datetime) -> bool:
        """False when the run was cancelled meanwhile."""
        remaining = due - workflow.now()
        if remaining > timedelta(0):
            try:
                await workflow.wait_condition(lambda: self._cancelled, timeout=remaining)
            except TimeoutError:
                pass
        return not self._cancelled
