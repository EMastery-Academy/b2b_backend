"""Nurturing series (automation matrix row 13): three awareness emails, one a week.

Started through the ``crm_start_nurture`` activity as its own workflow, id
``crm-nurture-{lead uuid}`` (one series per lead):

- by the lead journey on Retarget / Not a Lead (first email right away);
- at the end of a hesitant-customer sequence (first email a week after the sequence's closing
  email, ``first_delay_seconds``).

Before every email it re-reads the lead and stops when the customer is back in the sales flow
(a future meeting is booked, the lead converted or was marked attended) or the lead is
junk/deleted. Since v2 (patch ``crm-nurture-v2``) it also stops on a WhatsApp reply
(``customer_replied`` signal or the reply poller's record) and on an unsubscribe.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from app.modules.sales.domain.automation_matrix import phase, scaled
    from app.modules.sales.domain.models import LeadStage
    from app.modules.sales.workflows.activities import crm_sequence_gate, crm_step, crm_sync_lead

STATE_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    backoff_coefficient=2,
    maximum_interval=timedelta(minutes=5),
    maximum_attempts=0,
    non_retryable_error_types=["CrmLeadNotFound", "CrmNotConfigured"],
)
STEP_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=10),
    backoff_coefficient=2,
    maximum_interval=timedelta(minutes=10),
    maximum_attempts=6,
    non_retryable_error_types=["CrmNotConfigured", "CrmUnknownAction", "CrmEmailFailed"],
)
BACK_IN_SALES = frozenset({LeadStage.CONVERTED, LeadStage.ATTENDED, LeadStage.JUNK})


def nurture_workflow_id(lead_id: str) -> str:
    return f"crm-nurture-{lead_id}"


@workflow.defn
class NurtureWorkflow:
    def __init__(self) -> None:
        self._sent: list[str] = []
        self._stopped: str | None = None
        self._cancelled = False
        self._replied = False

    @workflow.signal
    async def cancel(self) -> None:
        self._cancelled = True

    @workflow.signal
    async def customer_replied(self) -> None:
        self._replied = True

    @workflow.query
    def state(self) -> dict:
        return {"sent": list(self._sent), "stopped": self._stopped}

    @workflow.run
    async def run(
        self, lead_id: str, bitrix_lead_id: int, time_scale: float = 1.0, first_delay_seconds: float = 0.0
    ) -> str:
        v2 = workflow.patched("crm-nurture-v2")
        started = workflow.now()
        if v2:
            started += timedelta(seconds=first_delay_seconds)
        for row in phase("nurture"):
            due = started + scaled(row.offset, time_scale)
            remaining = due - workflow.now()
            if remaining > timedelta(0):
                try:
                    await workflow.wait_condition(lambda: self._cancelled or (v2 and self._replied), timeout=remaining)
                except TimeoutError:
                    pass
            if self._cancelled:
                return "cancelled"
            if v2 and self._replied:
                self._stopped = "replied"
                return "stopped:replied"
            snapshot = await workflow.execute_activity(
                crm_sync_lead, lead_id, start_to_close_timeout=timedelta(minutes=1), retry_policy=STATE_RETRY
            )
            reason = self._stop_reason(snapshot)
            if reason is None and v2:
                gate = await workflow.execute_activity(
                    crm_sequence_gate,
                    {
                        "sequence": "nurture",
                        "lead_id": lead_id,
                        "bitrix_lead_id": bitrix_lead_id,
                        "started_at": started.isoformat(),
                        "row": f"r13:{row.message}",
                        "channel": "email",
                        "throttled": False,
                    },
                    start_to_close_timeout=timedelta(minutes=1),
                    retry_policy=STATE_RETRY,
                )
                reason = gate.get("stop")
            if reason:
                self._stopped = reason
                return f"stopped:{reason}"
            try:
                await workflow.execute_activity(
                    crm_step,
                    {
                        "workflow_id": workflow.info().workflow_id,
                        "step_key": f"r13:{row.message}",
                        "action": "email",
                        "entity": "lead",
                        "bitrix_id": bitrix_lead_id,
                        "lead_id": lead_id,
                        "params": {"template": row.message},
                    },
                    start_to_close_timeout=timedelta(minutes=2),
                    retry_policy=STEP_RETRY,
                )
            except ActivityError:
                workflow.logger.exception("crm nurture email failed", extra={"message": row.message})
            self._sent.append(str(row.message))
        return "completed"

    @staticmethod
    def _stop_reason(snapshot: dict) -> str | None:
        stage = snapshot.get("stage")
        if stage in BACK_IN_SALES:
            return str(stage)
        meeting = snapshot.get("meeting_at")
        if meeting and datetime.fromisoformat(meeting) > workflow.now() and not snapshot.get("missed"):
            return "meeting_booked"
        return None
