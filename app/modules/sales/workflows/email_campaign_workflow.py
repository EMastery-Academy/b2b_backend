"""One-off email campaign to a lead segment (``POST /admin/crm/campaigns/email``, AI ``emails.send_to_segment``).

Generalized from the webinar campaign: the audience (same filters as the lead list) is resolved when
the run starts, then each recipient is its own guarded step (``c:<subject>``), so a retry or a
re-run never emails anyone twice; those steps are the run log. Sends go out ``batch_size`` at a
time with ``pause_seconds`` between batches, and at most ``daily_cap`` per KSA day: the rest waits
for the next day. The send itself (``campaign_email``) re-checks the test-recipient filter,
unsubscribes and the unsubscribe link, as every other customer email does.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from app.modules.sales.workflows.activities import crm_email_campaign_audience, crm_step

RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=10),
    backoff_coefficient=2,
    maximum_interval=timedelta(minutes=5),
    maximum_attempts=5,
    non_retryable_error_types=["CrmNotConfigured", "CrmUnknownAction", "CrmEmailFailed"],
)
KSA = timedelta(hours=3)


def email_campaign_workflow_id(campaign_id: str) -> str:
    return f"crm-campaign-{campaign_id}"


@workflow.defn
class EmailCampaignWorkflow:
    def __init__(self) -> None:
        self._total = 0
        self._done = 0
        self._results: dict[str, int] = {}
        self._waiting_until: str | None = None

    @workflow.query
    def state(self) -> dict:
        return {"total": self._total, "done": self._done, "results": dict(self._results),
                "waiting_until": self._waiting_until}

    @workflow.run
    async def run(self, spec: dict) -> dict:
        """``spec``: campaign_id, template, filters, extra, daily_cap, batch_size, pause_seconds."""
        audience = await workflow.execute_activity(
            crm_email_campaign_audience,
            {**(spec.get("filters") or {}), "template": spec["template"]},
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=RETRY,
        )
        self._total = len(audience)
        cap = max(1, int(spec.get("daily_cap") or 500))
        batch_size = max(1, int(spec.get("batch_size") or 10))
        pause = float(spec.get("pause_seconds") or 0)
        sent_today, day, index = 0, self._ksa_day(), 0
        while index < len(audience):
            if self._ksa_day() != day:
                sent_today, day = 0, self._ksa_day()
            if sent_today >= cap:
                await self._wait_next_day()
                sent_today, day = 0, self._ksa_day()
            batch = audience[index : index + min(batch_size, cap - sent_today)]
            outcomes = await asyncio.gather(*(self._send(person, spec) for person in batch))
            for outcome in outcomes:
                self._results[outcome] = self._results.get(outcome, 0) + 1
            index += len(batch)
            self._done = index
            sent_today += sum(1 for outcome in outcomes if outcome == "succeeded")
            if pause and index < len(audience):
                await workflow.sleep(timedelta(seconds=pause))
        return {"total": self._total, "results": dict(self._results)}

    def _ksa_day(self):  # noqa: ANN202
        return (workflow.now() + KSA).date()

    async def _wait_next_day(self) -> None:
        now = workflow.now()
        local = now + KSA
        midnight = (local + timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0) - KSA
        self._waiting_until = midnight.isoformat()
        await workflow.sleep(midnight - now)
        self._waiting_until = None

    async def _send(self, person: dict, spec: dict) -> str:
        try:
            result = await workflow.execute_activity(
                crm_step,
                {
                    "workflow_id": workflow.info().workflow_id,
                    "step_key": f"c:{person['subject_key']}",
                    "action": "campaign_email",
                    "entity": "campaign",
                    "bitrix_id": 0,
                    "params": {
                        "template": spec["template"],
                        "email": person["email"],
                        "name": person.get("name"),
                        "company": person.get("company"),
                        "extra": spec.get("extra") or {},
                    },
                },
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=RETRY,
            )
            return str(result.get("status") or "unknown")
        except ActivityError:
            return "failed"
