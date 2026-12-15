"""One custom flow (domain/flows.py) for one marketing contact: the generic flow interpreter.

``FlowRunWorkflow`` walks a pinned copy of one published graph. Before every action and condition it
asks ``crm_flow_gate`` whether the run may go on (flows switched off, flow paused or archived,
unsubscribed, an exit tag or the intent goal → stop; a capped email already sent today → wait for
tomorrow). Actions run through marketing's ``crm_step`` guard (idempotent per workflow id + step
key, so a retry never sends twice); the steps land in ``crm.workflow_steps``. Queue
``TEMPORAL_MARKETING_TASK_QUEUE``; same workflow and activity names as the B2C backend.

``wait_event`` steps wait for the ``occurred`` signal the dispatcher sends (application/flows.py).
Id: ``crm-flow-{flow_id}-{email key}[-{yyyymm}]``.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from app.modules.marketing.domain import flows
    from app.modules.marketing.workflows.activities import crm_flow_gate, crm_marketing_run
    from app.modules.marketing.workflows.activities import marketing_step as crm_step
    from app.platform.calendar import BusinessCalendar, scaled

GATE_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    backoff_coefficient=2,
    maximum_interval=timedelta(minutes=5),
    maximum_attempts=0,  # DB / Bitrix outage: the run just waits
)
STEP_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=10),
    backoff_coefficient=2,
    maximum_interval=timedelta(minutes=10),
    maximum_attempts=6,
    non_retryable_error_types=["CrmNotConfigured", "CrmUnknownAction", "NotificationConfigError"],
)
MAX_DEFERRALS = 5
MAX_VISITS = 400  # the graph is acyclic; this only guards a corrupt pinned copy


@workflow.defn
class FlowRunWorkflow:
    def __init__(self) -> None:
        self._cancelled = False
        self._events: list[dict[str, Any]] = []
        self._done: list[str] = []
        self._at: str | None = None
        self._stopped: str | None = None

    @workflow.signal
    async def cancel(self) -> None:
        self._cancelled = True

    @workflow.signal
    async def occurred(self, event: dict) -> None:
        if len(self._events) < 500:
            self._events.append({"on": event.get("on"), "value": event.get("value")})

    @workflow.query
    def state(self) -> dict:
        return {"done": list(self._done), "at": self._at, "stopped": self._stopped}

    @workflow.run
    async def run(self, spec: dict) -> str:
        """``spec``: flow_id, version, graph, email, email_key, lead_id?, anchor, time_scale."""
        graph = flows.read(spec["graph"])
        trigger = graph.props(graph.trigger) if graph.trigger else {}
        scale = float(spec.get("time_scale") or 1.0)
        node = graph.next(graph.trigger) if graph.trigger else None
        visits = 0
        while node is not None and visits < MAX_VISITS:
            visits += 1
            self._at = node
            kind = graph.node(node).get("type")
            props = graph.props(node)
            handle = "next"
            if kind == "exit":
                break
            if kind == "wait":
                due = workflow.now() + (scaled(flows.wait_delay(props), scale) if scale > 1 else flows.wait_delay(props))
                if scale <= 1 and props.get("business_hours", True):
                    due = BusinessCalendar().next_open(due)
                if not await self._sleep_until(due):
                    return await self._finish(spec, "cancelled")
            elif kind == "wait_event":
                handle = await self._wait_event(props, scale)
                if handle is None:
                    return await self._finish(spec, "cancelled")
            elif kind == "split":
                handle = flows.split_branch(str(spec["email_key"]), node, int(props.get("percent_a") or 50))
            elif kind in ("condition", *flows.ACTION_TYPES):
                gate = await self._gate(spec, trigger, capped=kind == "send_email" and props.get("capped", True) is not False, scale=scale)
                if gate is None:
                    return await self._finish(spec, "cancelled")
                if gate.get("stop"):
                    return await self._finish(spec, str(gate["stop"]))
                if kind == "condition":
                    handle = "yes" if flows.check(
                        props, gate.get("tags") or [], gate.get("intent"), is_lead=bool(gate.get("is_lead"))
                    ) else "no"
                else:
                    await self._act(spec, node, kind, props, gate)
            self._done.append(node)
            node = graph.next(node, handle)
        return await self._finish(spec, None)

    # ------------------------------------------------------------------ helpers

    async def _gate(self, spec: dict, trigger: dict, *, capped: bool, scale: float) -> dict | None:
        gate: dict = {}
        for _ in range(MAX_DEFERRALS + 1):
            gate = await workflow.execute_activity(
                crm_flow_gate,
                {
                    "flow_id": spec["flow_id"],
                    "email": spec["email"],
                    "email_key": spec["email_key"],
                    "lead_id": spec.get("lead_id"),
                    "trigger": {k: trigger.get(k) for k in ("exit_tags", "exit_intent", "require_lead")},
                    "capped": capped,
                },
                start_to_close_timeout=timedelta(minutes=1),
                retry_policy=GATE_RETRY,
            )
            wait_until = gate.get("wait_until")
            if gate.get("stop") or not wait_until:
                return gate
            later = datetime.fromisoformat(wait_until)
            if scale > 1:
                later = workflow.now() + scaled(later - workflow.now(), scale)
            if not await self._sleep_until(later):
                return None
        return gate

    async def _act(self, spec: dict, node: str, kind: str, props: dict, gate: dict) -> None:
        automation = flows.run_automation(str(spec["flow_id"]))
        base = {"automation": automation, "row": node, "email": spec["email"], "email_key": spec["email_key"], "lead_id": spec.get("lead_id")}
        entity, bitrix_id = "contact", 0
        target = gate.get("target") or {}
        if kind == "send_email":
            action = "marketing_email"
            params = {**base, "templates": flows.variant_keys(props, gate.get("tags") or []), "capped": props.get("capped", True) is not False}
        elif kind == "rep_task":
            action, params = "marketing_signal", {**base, "signal": props.get("signal")}
        elif kind == "add_tag":
            action, params = "marketing_tag", {**base, "tags": [props.get("tag")]}
        elif kind in ("comment", "whatsapp", "crm_move", "crm_update") and not target:
            action, params = "flow_skip", {"reason": "no_bitrix_record"}
        elif kind == "comment":
            action, params = "comment", {"text": str(props.get("text") or "")}
            entity, bitrix_id = str(target["entity"]), int(target["bitrix_id"])
        elif kind == "crm_move":
            action, params = "crm_move", {**base, "stage": props.get("stage")}
            entity, bitrix_id = str(target["entity"]), int(target["bitrix_id"])
        elif kind == "crm_update":
            action, params = "crm_update", {**base, "fields": dict(props.get("fields") or {})}
            entity, bitrix_id = str(target["entity"]), int(target["bitrix_id"])
        else:  # whatsapp
            action, params = "whatsapp", {"template": props.get("template")}
            entity, bitrix_id = str(target["entity"]), int(target["bitrix_id"])
        try:
            await workflow.execute_activity(
                crm_step,
                {
                    "workflow_id": workflow.info().workflow_id,
                    "step_key": f"flow:{node}",
                    "action": action,
                    "entity": entity,
                    "bitrix_id": bitrix_id,
                    "lead_id": spec.get("lead_id"),
                    "params": params,
                },
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=STEP_RETRY,
            )
        except ActivityError:
            workflow.logger.exception("crm flow step failed", extra={"node": node})

    async def _wait_event(self, props: dict, scale: float) -> str | None:
        """'event' when a matching occurrence arrives, 'timeout' after the timeout, None if cancelled."""
        start = len(self._events)

        def hit() -> bool:
            return self._cancelled or any(
                flows.event_matches(props, str(e.get("on")), e.get("value")) for e in self._events[start:]
            )

        timeout = timedelta(days=int(props.get("timeout_days") or 1))
        if scale > 1:
            timeout = scaled(timeout, scale)
        try:
            await workflow.wait_condition(hit, timeout=timeout)
        except TimeoutError:
            return None if self._cancelled else "timeout"
        return None if self._cancelled else "event"

    async def _finish(self, spec: dict, reason: str | None) -> str:
        self._stopped = reason
        status = "completed" if reason is None else "cancelled" if reason == "cancelled" else "stopped"
        try:
            await workflow.execute_activity(
                crm_marketing_run,
                {
                    "workflow_id": workflow.info().workflow_id,
                    "automation": flows.run_automation(str(spec["flow_id"])),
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
            workflow.logger.exception("crm flow run projection failed")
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
