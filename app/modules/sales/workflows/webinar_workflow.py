"""Webinar invitation campaign (automation matrix row 20), started from the admin API.

Sends the ``webinar_invite`` email to every customer carrying the audience tag (e.g.
SA-Nurture), ten at a time. Each recipient is its own guarded step (``r20:<customer>``), so a
retry or a re-run of the same campaign id never emails anyone twice.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from app.modules.sales.workflows.activities import crm_campaign_audience, crm_step

RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=10),
    backoff_coefficient=2,
    maximum_interval=timedelta(minutes=5),
    maximum_attempts=5,
    non_retryable_error_types=["CrmNotConfigured", "CrmUnknownAction", "CrmEmailFailed"],
)
BATCH = 10


def webinar_workflow_id(campaign: str) -> str:
    return f"crm-webinar-{campaign}"


@workflow.defn
class WebinarCampaignWorkflow:
    def __init__(self) -> None:
        self._total = 0
        self._results: dict[str, int] = {}

    @workflow.query
    def state(self) -> dict:
        return {"total": self._total, "results": dict(self._results)}

    @workflow.run
    async def run(self, campaign: dict) -> dict:
        """``campaign``: audience_tag, exclude_tags, webinar {title, starts_at_label, link, lines, link_label}."""
        audience = await workflow.execute_activity(
            crm_campaign_audience,
            args=[campaign["audience_tag"], list(campaign.get("exclude_tags") or [])],
            start_to_close_timeout=timedelta(minutes=2),
            retry_policy=RETRY,
        )
        self._total = len(audience)
        for start in range(0, len(audience), BATCH):
            batch = audience[start : start + BATCH]
            outcomes = await asyncio.gather(*(self._send(person, campaign) for person in batch))
            for outcome in outcomes:
                self._results[outcome] = self._results.get(outcome, 0) + 1
        return {"total": self._total, "results": dict(self._results)}

    async def _send(self, person: dict, campaign: dict) -> str:
        try:
            result = await workflow.execute_activity(
                crm_step,
                {
                    "workflow_id": workflow.info().workflow_id,
                    "step_key": f"r20:{person['subject_key']}",
                    "action": "campaign_email",
                    "entity": "campaign",
                    "bitrix_id": 0,
                    "params": {
                        "template": "webinar_invite",
                        "email": person["email"],
                        "name": person.get("name"),
                        "company": person.get("company"),
                        "webinar": campaign.get("webinar") or {},
                    },
                },
                start_to_close_timeout=timedelta(minutes=2),
                retry_policy=RETRY,
            )
            return str(result.get("status") or "unknown")
        except ActivityError:
            return "failed"
