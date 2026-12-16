"""Tells the customer about a meeting change the journey cannot see in the CRM date: a cancellation,
or a new link / repeated time (application/meetings.py). Each message is a guarded step, so the same
change is never announced twice."""

from __future__ import annotations

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from app.modules.sales.workflows.activities import crm_step

RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=10),
    backoff_coefficient=2,
    maximum_interval=timedelta(minutes=5),
    maximum_attempts=5,
    non_retryable_error_types=["CrmNotConfigured", "CrmUnknownAction", "CrmEmailFailed", "CrmWhatsAppFailed"],
)
MESSAGES = {
    "cancelled": ({"template": "meeting_cancelled"}, {"template": "sa_meeting_cancelled"}),
    "updated": ({"template": "meeting_confirmed"}, {"template": "meeting_confirmed", "moved": True}),
}


def meeting_notice_workflow_id(meeting_id: str, kind: str, revision: int) -> str:
    return f"crm-meeting-{meeting_id}-{kind}-{int(revision)}"


@workflow.defn
class MeetingNoticeWorkflow:
    @workflow.run
    async def run(self, notice: dict) -> dict:
        """``notice``: kind (cancelled | updated), entity, bitrix_id, lead_id, meeting_at (ISO)."""
        email, whatsapp = MESSAGES[notice["kind"]]
        return {
            "email": await self._send(notice, "email", email),
            "whatsapp": await self._send(notice, "whatsapp", whatsapp),
        }

    async def _send(self, notice: dict, channel: str, params: dict) -> str:
        try:
            result = await workflow.execute_activity(
                crm_step,
                {"workflow_id": workflow.info().workflow_id, "step_key": channel, "action": channel,
                 "entity": notice["entity"], "bitrix_id": notice["bitrix_id"], "lead_id": notice.get("lead_id"),
                 "params": {**params, "meeting_at": notice["meeting_at"]}},
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=RETRY,
            )
        except ActivityError:
            workflow.logger.exception("crm meeting notice failed")
            return "failed"
        return str(result["status"])
