"""Track 2 of the Sales Academy matrix: one follow-up sequence for a hesitant customer.

``HesitantSequenceWorkflow`` runs the rows of one sequence in ``SEQUENCES``
(domain/automation_matrix.py):

    A nobooking       registered, never booked      WA +4h · email d1 · WA d3 · email d5 · WA d7 · email d10
    B noshow          booked, marked Missed         WA now · email +24h · WA +3d · email +7d
    C attended_quiet  attended, then silence        WA d3 · email d5 · WA d8 · email d12
    D quote           quote sent, then silence      WA +1h · WA +2d · email +5d · WA +10d · email +15d

Before every row the ``crm_sequence_gate`` activity re-reads Bitrix and our DB. It stops the
sequence on a reply (WhatsApp, or the rep's "customer replied" field), a booking, a stage change
or an unsubscribe. It also defers a WhatsApp row to the next day when the customer already got
one WhatsApp today. A sequence that runs to its end tags ``SA-Nurture`` and starts the nurture
series a week after the closing email.

Started (``ParentClosePolicy`` does not apply: it is started from an activity) by the lead journey
(A at intake, B on "Meeting Missed"), and by the SA-Attended / SA-Quote steps (C, D). One run per
id ``crm-seq-{sequence}-{subject}[-{ref}]``; a finished run is never restarted.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from app.modules.sales.domain.automation_matrix import (
        NURTURE_AFTER_SEQUENCE,
        Tag,
        scaled,
        sequence_rows,
    )
    from app.modules.sales.domain.policies import BusinessCalendar
    from app.modules.sales.workflows.activities import (
        crm_sequence_gate,
        crm_start_nurture,
        crm_step,
    )

GATE_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    backoff_coefficient=2,
    maximum_interval=timedelta(minutes=5),
    maximum_attempts=0,  # Bitrix outage: the sequence just waits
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
        "NotificationConfigError",
        "NotificationRecipientMissing",
    ],
)
MAX_DEFERRALS = 4  # "one WhatsApp a day" never pushes a row more than a few days


def sequence_workflow_id(sequence: str, *, lead_id: str | None, deal_id: int | None, ref: str | None = None) -> str:
    subject = lead_id or f"deal-{int(deal_id or 0)}"
    return f"crm-seq-{sequence}-{subject}" + (f"-{ref}" if ref else "")


@workflow.defn
class HesitantSequenceWorkflow:
    def __init__(self) -> None:
        self._cancelled = False
        self._replied = False
        self._sent: list[str] = []
        self._stopped: str | None = None
        self._next: str | None = None

    @workflow.signal
    async def customer_replied(self) -> None:
        self._replied = True

    @workflow.signal
    async def cancel(self) -> None:
        self._cancelled = True

    @workflow.query
    def state(self) -> dict:
        return {"sent": list(self._sent), "stopped": self._stopped, "next": self._next}

    @workflow.run
    async def run(self, spec: dict) -> str:
        """``spec``: sequence, lead_id?, bitrix_lead_id?, deal_id?, anchor (iso), time_scale, ref?."""
        sequence = str(spec["sequence"])
        anchor = datetime.fromisoformat(spec["anchor"])
        started = workflow.now()
        scale = float(spec.get("time_scale") or 1.0)
        calendar = BusinessCalendar()

        for row in sequence_rows(sequence):
            due = anchor + scaled(row.offset, scale) if scale > 1 else calendar.next_open(anchor + row.offset)
            self._next = row.step
            if not await self._sleep_until(due):
                return self._stop("cancelled" if self._cancelled else "replied")
            for _ in range(MAX_DEFERRALS + 1):
                gate = await workflow.execute_activity(
                    crm_sequence_gate,
                    {
                        **self._subject(spec),
                        "sequence": sequence,
                        "ref": spec.get("ref"),
                        "started_at": started.isoformat(),
                        "anchor": spec["anchor"],
                        "row": row.step,
                        "channel": row.channel,
                        "throttled": row.throttled,
                    },
                    start_to_close_timeout=timedelta(minutes=1),
                    retry_policy=GATE_RETRY,
                )
                if gate.get("stop"):
                    return self._stop(str(gate["stop"]))
                wait_until = gate.get("wait_until")
                if not wait_until:
                    break
                later = datetime.fromisoformat(wait_until)
                if scale > 1:
                    later = workflow.now() + scaled(later - workflow.now(), scale)
                if not await self._sleep_until(later):
                    return self._stop("cancelled" if self._cancelled else "replied")
            if row.tag is not None:
                await self._step(spec, f"{row.step}:tag", "tag", {"tag": row.tag.value})
            await self._step(spec, row.step, row.channel, {"template": row.message, "sequence": sequence})
            self._sent.append(row.step)

        self._next = "nurture"
        await self._to_nurture(spec, sequence, scale)
        return "completed"

    # ------------------------------------------------------------------ helpers

    async def _to_nurture(self, spec: dict, sequence: str, scale: float) -> None:
        """No answer to the whole sequence: SA-Nurture, then the weekly nurture series."""
        await self._step(spec, "nurture:tag", "tag", {"tag": Tag.NURTURE.value})
        if spec.get("lead_id") and spec.get("bitrix_lead_id"):
            delay = scaled(NURTURE_AFTER_SEQUENCE, scale)
            try:
                await workflow.execute_activity(
                    crm_start_nurture,
                    args=[spec["lead_id"], int(spec["bitrix_lead_id"]), scale, delay.total_seconds()],
                    start_to_close_timeout=timedelta(minutes=1),
                    retry_policy=STEP_RETRY,
                )
            except ActivityError:
                workflow.logger.exception("crm sequence nurture start failed")
        await self._step(
            spec,
            "nurture:comment",
            "comment",
            {"text": "انتهت متابعات العميل المتردد بدون تفاعل: أُضيف إلى قائمة Nurturing (SA-Nurture)."},
        )

    def _stop(self, reason: str) -> str:
        self._stopped = reason
        return f"stopped:{reason}"

    async def _sleep_until(self, due: datetime) -> bool:
        """False when the customer replied or the sequence was cancelled meanwhile."""
        remaining = due - workflow.now()
        if remaining > timedelta(0):
            try:
                await workflow.wait_condition(lambda: self._cancelled or self._replied, timeout=remaining)
            except TimeoutError:
                pass
        return not (self._cancelled or self._replied)

    @staticmethod
    def _subject(spec: dict) -> dict:
        return {
            "lead_id": spec.get("lead_id"),
            "bitrix_lead_id": spec.get("bitrix_lead_id"),
            "deal_id": spec.get("deal_id"),
        }

    async def _step(self, spec: dict, step_key: str, action: str, params: dict) -> dict:
        # A deal (converted lead or quote) is where the rep works now: messages and comments go there.
        deal_id = spec.get("deal_id")
        entity, bitrix_id = ("deal", int(deal_id)) if deal_id else ("lead", int(spec["bitrix_lead_id"]))
        try:
            return await workflow.execute_activity(
                crm_step,
                {
                    "workflow_id": workflow.info().workflow_id,
                    "step_key": step_key,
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
            workflow.logger.exception("crm sequence step failed", extra={"step": step_key})
            return {"status": "failed"}
