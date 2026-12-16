"""Runs one sales journey graph (domain/journey_flows.py) for one customer.

Started by the lead / deal journeys through the ``start_journey`` step (``crm_step``) with a pinned
copy of the graph, so publishing a new version never changes a run in progress.

What staff draw decides the steps and their timing. What the engine keeps, whatever they draw:

- After the first timed wait every step is a follow-up: ``crm_journey_gate`` re-reads the CRM and our
  database first and stops the run on a reply, an unsubscribe, a booking, a stage change or when the
  journey was switched off. The steps around a meeting are checked against that meeting instead.
- One follow-up WhatsApp per customer per day; nurture emails share marketing's one-a-day limit.
- ``once_tag`` journeys (attended, won) send nothing to a customer who already has the tag.
- Each step runs once per run (``crm_step``, keyed by the step's id in the graph).

Waits add up on a planned clock that starts at ``anchor``; a step held until the sending window opens
or by the daily limit does not push the ones after it.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from app.modules.sales.domain import journey_flows as jf
    from app.modules.sales.domain.automation_matrix import scaled
    from app.modules.sales.domain.policies import BusinessCalendar, iso
    from app.modules.sales.workflows.activities import (
        crm_journey_gate,
        crm_journey_has_tag,
        crm_journey_run,
        crm_step,
    )
    from app.platform.flow_graph import read, split_branch, wait_delay

GATE_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    backoff_coefficient=2,
    maximum_interval=timedelta(minutes=5),
    maximum_attempts=0,  # CRM outage: the journey just waits
    non_retryable_error_types=["CrmNotConfigured", "CrmLeadNotFound"],
)
STEP_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=10),
    backoff_coefficient=2,
    maximum_interval=timedelta(minutes=10),
    maximum_attempts=6,
    non_retryable_error_types=[
        "CrmNotConfigured",
        "CrmUnknownAction",
        "CrmEmailFailed",
        "NotificationConfigError",
        "NotificationRecipientMissing",
    ],
)
MAX_DEFERRALS = 4  # the daily limits never push a step more than a few days


class _Stop(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@workflow.defn
class JourneyFlowWorkflow:
    def __init__(self) -> None:
        self._cancelled = False
        self._replied = False
        self._done: list[str] = []
        self._node: str | None = None
        self._stopped: str | None = None
        self._followup = False
        self._gate_due = False  # time passed since the last check
        self._once = False

    @workflow.signal
    async def customer_replied(self) -> None:
        self._replied = True

    @workflow.signal
    async def cancel(self) -> None:
        self._cancelled = True

    @workflow.query
    def state(self) -> dict:
        return {"journey": self._spec.get("journey"), "version": self._spec.get("version"), "node": self._node,
                "done": list(self._done), "stopped": self._stopped}

    @workflow.run
    async def run(self, spec: dict) -> str:
        """``spec``: see ``activities._start_journey``."""
        self._spec = spec
        self._journey = jf.JOURNEYS[str(spec["journey"])]
        self._graph = read(spec["graph"])
        self._scale = float(spec.get("time_scale") or 1.0)
        self._calendar = BusinessCalendar()
        self._started = workflow.now()
        self._planned = datetime.fromisoformat(spec["anchor"])
        self._followup = self._gate_due = self._journey.always_gated
        try:
            await self._walk()
        except _Stop as stop:
            self._stopped = stop.reason
            await self._mark("stopped", detail=stop.reason)
            return f"stopped:{stop.reason}"
        await self._mark("completed")
        return "completed"

    async def _walk(self) -> None:
        first_delay = float(self._spec.get("first_delay_seconds") or 0)
        if first_delay:
            self._planned += timedelta(seconds=first_delay)
            await self._sleep_until(self._planned)
        elif self._journey.start_in_window:
            await self._sleep_until(self._planned if self._scale > 1 else self._calendar.next_open(self._planned))
        else:
            await self._mark("running")
        node = self._graph.next(self._graph.trigger) if self._graph.trigger else None
        while node is not None:
            self._node = node
            kind, props, handle = self._graph.node(node)["type"], self._graph.props(node), "next"
            if kind == "exit":
                return
            if kind == "wait":
                await self._wait(props)
            elif kind == "wait_meeting":
                handle = await self._wait_meeting(node, props)
            elif kind == "condition":
                handle = "yes" if await self._check(props) else "no"
            elif kind == "split":
                handle = split_branch(self._subject(), node, int(props.get("percent_a") or 50))
            else:
                await self._act(node, kind, props)
                if kind == "move_status":
                    return  # the new status starts its own run
            node = self._graph.next(node, handle)

    # ------------------------------------------------------------------ control steps

    async def _wait(self, props: dict) -> None:
        self._planned += scaled(wait_delay(props), self._scale)
        due = self._planned
        if props.get("business_hours", True) is not False and self._scale <= 1:
            due = self._calendar.next_open(due)
        self._followup = self._gate_due = True
        await self._sleep_until(due)

    async def _wait_meeting(self, node: str, props: dict) -> str:
        """``next`` at the chosen moment; ``passed`` when it is already gone (or no meeting is known)."""
        before = props.get("when") == "before"
        meeting = self._spec.get("meeting_at")
        due = None
        if meeting:
            offset = scaled(wait_delay(props), self._scale)
            start = datetime.fromisoformat(meeting)
            end = start + scaled(timedelta(minutes=int(self._spec.get("meeting_minutes") or 30)), self._scale)
            due = start - offset if before else end + offset
        if due is not None and due > workflow.now():
            self._planned, self._gate_due = due, True
            await self._sleep_until(due)
            return "next"
        if not before:
            self._planned = workflow.now()
        return "passed" if self._graph.next(node, "passed") or before else "next"

    async def _check(self, props: dict) -> bool:
        answer = jf.pure_check(props, moved=bool(self._spec.get("moved")), level=int(self._spec.get("level") or 0),
                               is_deal=self._target()[0] == "deal")
        if answer is not None:
            return answer
        return await workflow.execute_activity(
            crm_journey_has_tag,
            {"lead_id": self._spec.get("lead_id"), "deal_id": self._spec.get("deal_id"), "tag": props.get("value")},
            start_to_close_timeout=timedelta(minutes=1),
            retry_policy=GATE_RETRY,
        )

    async def _sleep_until(self, due: datetime) -> None:
        if due > workflow.now():
            await self._mark("running", next_run_at=due)
            try:
                await workflow.wait_condition(self._interrupted, timeout=due - workflow.now())
            except TimeoutError:
                pass
        if self._cancelled:
            raise _Stop("cancelled")
        if self._interrupted():
            raise _Stop("replied")

    def _interrupted(self) -> bool:
        return self._cancelled or (self._replied and self._followup and self._journey.gate != "meeting")

    # ------------------------------------------------------------------ actions

    async def _act(self, node: str, kind: str, props: dict) -> None:
        if self._interrupted():
            raise _Stop("cancelled" if self._cancelled else "replied")
        template = str(props.get("template") or "")
        throttled = kind == "whatsapp" and self._followup and jf.throttled(self._journey.key, template)
        capped = kind == "send_email" and self._journey.key == "nurture"
        if self._gate_due or throttled or capped:
            await self._gate(node, kind, throttled=throttled, capped=capped)
        if self._journey.once_tag is not None and not self._once:
            self._once = True
            guard = await self._step("once:tag", "tag", {"tag": self._journey.once_tag.value})
            if guard.get("detail") == "already_tagged":
                raise _Stop("already_sent")  # the other journey (lead or deal) already did this
        action, params = self._command(kind, props)
        await self._step(node, action, params)
        self._done.append(node)

    def _command(self, kind: str, props: dict) -> tuple[str, dict]:
        spec = self._spec
        base: dict = {"journey": self._journey.key}
        if spec.get("meeting_at"):
            base["meeting_at"] = spec["meeting_at"]
        if kind == "send_email":
            return "email", {**base, "template": props.get("template_key"), **(spec.get("links") or {})}
        if kind == "whatsapp":
            return "whatsapp", {**base, "template": props.get("template")}
        if kind == "add_tag":
            return "tag", {"tag": props.get("tag")}
        if kind == "comment":
            return "comment", {**base, "text": props.get("text")}
        if kind == "task":
            hours = float(props.get("due_hours") or 4)
            now = workflow.now()
            deadline = now + scaled(timedelta(hours=hours), self._scale) if self._scale > 1 \
                else self._calendar.add_business_hours(now, hours)
            return "task", {**base, "title": props.get("title"), "description": props.get("description") or "",
                            "to": props.get("to") or "rep", "deadline": iso(deadline)}
        if kind == "move_status":
            return "move_lead_status", {"rung": props.get("to"), "expect": spec.get("status")}
        if kind == "start_nurture":
            delay = scaled(timedelta(days=int(props.get("delay_days") or 0)), self._scale)
            return "start_journey", {"journey": "nurture", "first_delay_seconds": delay.total_seconds(),
                                     "origin": self._journey.key}
        return kind, dict(props)

    async def _gate(self, node: str, kind: str, *, throttled: bool, capped: bool) -> None:
        spec = self._spec
        for _ in range(MAX_DEFERRALS + 1):
            gate = await workflow.execute_activity(
                crm_journey_gate,
                {
                    **{name: spec.get(name) for name in ("lead_id", "bitrix_lead_id", "deal_id", "entity", "ref",
                                                         "meeting_at", "status", "origin")},
                    "journey": self._journey.key,
                    "sequence": self._journey.gate,
                    "followup": self._followup,
                    "started_at": self._started.isoformat(),
                    "row": node,
                    "channel": "whatsapp" if kind == "whatsapp" else "email" if kind == "send_email" else kind,
                    "throttled": throttled,
                    "capped": capped,
                },
                start_to_close_timeout=timedelta(minutes=1),
                retry_policy=GATE_RETRY,
            )
            if gate.get("stop"):
                raise _Stop(str(gate["stop"]))
            self._gate_due = False
            if not gate.get("wait_until"):
                return
            later = datetime.fromisoformat(gate["wait_until"])
            if self._scale > 1:
                later = workflow.now() + scaled(later - workflow.now(), self._scale)
            await self._sleep_until(later)

    # ------------------------------------------------------------------ helpers

    def _target(self) -> tuple[str, int]:
        """Where messages and notes go: the record the moment happened on, else the deal once there is one."""
        spec = self._spec
        if self._journey.key not in ("meeting", "no_answer", "registered") and spec.get("deal_id"):
            return "deal", int(spec["deal_id"])
        if spec.get("entity") == "deal":
            return "deal", int(spec["deal_id"])
        return "lead", int(spec["bitrix_lead_id"])

    def _subject(self) -> str:
        return str(self._spec.get("lead_id") or f"deal-{self._spec.get('deal_id')}")

    async def _step(self, step_key: str, action: str, params: dict) -> dict:
        entity, bitrix_id = self._target()
        try:
            return await workflow.execute_activity(
                crm_step,
                {
                    "workflow_id": workflow.info().workflow_id,
                    "step_key": step_key,
                    "action": action,
                    "entity": entity,
                    "bitrix_id": bitrix_id,
                    "lead_id": self._spec.get("lead_id"),
                    "params": params,
                },
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=STEP_RETRY,
            )
        except ActivityError:
            # A failed message is recorded and never blocks the ones after it.
            workflow.logger.exception("crm journey step failed", extra={"step": step_key})
            return {"status": "failed"}

    async def _mark(self, status: str, *, next_run_at: datetime | None = None, detail: str | None = None) -> None:
        """The run's row for the dashboard (best effort)."""
        try:
            await workflow.execute_activity(
                crm_journey_run,
                {
                    "workflow_id": workflow.info().workflow_id,
                    "journey": self._journey.key,
                    "version": int(self._spec.get("version") or 0),
                    "lead_id": self._spec.get("lead_id"),
                    "deal_id": self._spec.get("deal_id"),
                    "status": status,
                    "node": self._node,
                    "next_run_at": iso(next_run_at) if next_run_at else None,
                    "detail": detail,
                },
                start_to_close_timeout=timedelta(seconds=30),
                retry_policy=STEP_RETRY,
            )
        except ActivityError:
            workflow.logger.warning("crm journey projection failed")
