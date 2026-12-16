"""Start and wake the CRM journeys on Temporal.

Journeys are addressed by deterministic ids, so every caller (intake, webhook,
reconciler, the lead journey itself) can "signal-with-start" without knowing
whether the workflow is already running:

- lead: ``crm-lead-{crm.leads.lead_id}``
- deal: ``crm-deal-{bitrix deal id}``
- editable journey: ``crm-journey-{key}-{subject}[-{ref}]`` (nurture keeps ``crm-nurture-{lead_id}``)
- nurture: ``crm-nurture-{lead_id}``; hesitant-customer sequence: ``crm-seq-{sequence}-{subject}[-{ref}]``
"""

from __future__ import annotations

import asyncio

from temporalio.client import Client
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError

from app.core.config import Settings, get_settings
from app.modules.temporal.infrastructure.client import connect_temporal_client

_client: Client | None = None
_lock = asyncio.Lock()

SIGNAL = "bitrix_changed"
REPLY_SIGNAL = "customer_replied"


def lead_workflow_id(lead_id: str) -> str:
    return f"crm-lead-{lead_id}"


def deal_workflow_id(bitrix_deal_id: int) -> str:
    return f"crm-deal-{int(bitrix_deal_id)}"


class CrmWorkflowStarter:
    def __init__(self, client: Client, settings: Settings) -> None:
        self._client = client
        self._queue = settings.temporal_sales_task_queue

    async def start_lead_journey(self, lead_id: str) -> str:
        from app.modules.sales.workflows.lead_workflow import LeadJourneyWorkflow

        workflow_id = lead_workflow_id(lead_id)
        try:
            await self._client.start_workflow(
                LeadJourneyWorkflow.run,
                lead_id,
                id=workflow_id,
                task_queue=self._queue,
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
            )
        except WorkflowAlreadyStartedError:
            pass
        return workflow_id

    async def signal_lead_journey(self, lead_id: str) -> None:
        """Wake the journey; start a new run when it is closed (a reopened lead)."""
        from app.modules.sales.workflows.lead_workflow import LeadJourneyWorkflow

        await self._client.start_workflow(
            LeadJourneyWorkflow.run,
            lead_id,
            id=lead_workflow_id(lead_id),
            task_queue=self._queue,
            start_signal=SIGNAL,
        )

    async def signal_deal_journey(self, bitrix_deal_id: int) -> str:
        from app.modules.sales.workflows.deal_workflow import DealJourneyWorkflow

        workflow_id = deal_workflow_id(bitrix_deal_id)
        await self._client.start_workflow(
            DealJourneyWorkflow.run,
            args=[int(bitrix_deal_id), None],
            id=workflow_id,
            task_queue=self._queue,
            start_signal=SIGNAL,
        )
        return workflow_id

    async def notify_lead_reply(self, lead_id: str) -> bool:
        return await self._notify_reply(lead_workflow_id(lead_id))

    async def start_nurture(
        self, lead_id: str, bitrix_lead_id: int, time_scale: float = 1.0, first_delay_seconds: float = 0.0
    ) -> str:
        """The weekly nurturing emails, once per lead (a finished series is not restarted)."""
        from app.modules.sales.workflows.nurture_workflow import NurtureWorkflow, nurture_workflow_id

        workflow_id = nurture_workflow_id(lead_id)
        try:
            await self._client.start_workflow(
                NurtureWorkflow.run,
                args=[lead_id, int(bitrix_lead_id), float(time_scale), float(first_delay_seconds)],
                id=workflow_id,
                task_queue=self._queue,
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
            )
        except WorkflowAlreadyStartedError:
            pass
        return workflow_id

    async def start_sequence(self, spec: dict) -> str:
        """Track 2: one hesitant-customer sequence (a finished or stopped one is not restarted)."""
        from app.modules.sales.workflows.sequence_workflow import HesitantSequenceWorkflow, sequence_workflow_id

        ref = spec.get("ref")
        workflow_id = sequence_workflow_id(
            spec["sequence"], lead_id=spec.get("lead_id"), deal_id=spec.get("deal_id"), ref=ref if ref else None
        )
        try:
            await self._client.start_workflow(
                HesitantSequenceWorkflow.run,
                spec,
                id=workflow_id,
                task_queue=self._queue,
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
            )
        except WorkflowAlreadyStartedError:
            pass
        return workflow_id

    async def start_journey(self, spec: dict) -> str:
        """One run of an editable journey (a finished or stopped one is not restarted)."""
        from app.modules.sales.domain.journey_flows import journey_workflow_id
        from app.modules.sales.workflows.journey_flow_workflow import JourneyFlowWorkflow

        workflow_id = journey_workflow_id(
            spec["journey"], lead_id=spec.get("lead_id"), deal_id=spec.get("deal_id"), ref=spec.get("ref"))
        try:
            await self._client.start_workflow(
                JourneyFlowWorkflow.run,
                spec,
                id=workflow_id,
                task_queue=self._queue,
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
            )
        except WorkflowAlreadyStartedError:
            pass
        return workflow_id

    async def start_webinar(self, campaign_id: str, campaign: dict) -> str:
        """Row 20: one campaign run per id (a repeated id is refused, never re-sent)."""
        from app.modules.sales.workflows.webinar_workflow import WebinarCampaignWorkflow, webinar_workflow_id

        workflow_id = webinar_workflow_id(campaign_id)
        await self._client.start_workflow(
            WebinarCampaignWorkflow.run,
            campaign,
            id=workflow_id,
            task_queue=self._queue,
            id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
        )
        return workflow_id

    async def start_email_campaign(self, campaign_id: str, spec: dict) -> str:
        """A segment email campaign: one run per id (a repeated id is refused, never re-sent)."""
        from app.modules.sales.workflows.email_campaign_workflow import (
            EmailCampaignWorkflow,
            email_campaign_workflow_id,
        )

        workflow_id = email_campaign_workflow_id(campaign_id)
        await self._client.start_workflow(
            EmailCampaignWorkflow.run,
            spec,
            id=workflow_id,
            task_queue=self._queue,
            id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
        )
        return workflow_id

    async def start_meeting_notice(self, notice: dict) -> str:
        """Email + WhatsApp about a cancelled or re-linked meeting, once per change."""
        from app.modules.sales.workflows.meeting_notice_workflow import MeetingNoticeWorkflow, meeting_notice_workflow_id

        workflow_id = meeting_notice_workflow_id(notice["meeting_id"], notice["kind"], notice["revision"])
        try:
            await self._client.start_workflow(
                MeetingNoticeWorkflow.run,
                notice,
                id=workflow_id,
                task_queue=self._queue,
                id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
            )
        except WorkflowAlreadyStartedError:
            pass
        return workflow_id

    async def notify_deal_reply(self, bitrix_deal_id: int) -> bool:
        return await self._notify_reply(deal_workflow_id(bitrix_deal_id))

    async def wake_lead_journey(self, lead_id: str) -> bool:
        """Wake an open lead journey (it re-reads the CRM). Never starts one. False = not running."""
        try:
            await self._client.get_workflow_handle(lead_workflow_id(lead_id)).signal(SIGNAL)
        except RPCError:
            return False
        return True

    async def cancel_workflow(self, workflow_id: str) -> bool:
        """Ask a journey, sequence or nurture series to stop (its ``cancel`` signal). False = not running."""
        try:
            await self._client.get_workflow_handle(workflow_id).signal("cancel")
        except RPCError:
            return False
        return True

    async def describe_workflow(self, workflow_id: str) -> dict | None:
        """Temporal status of a workflow and, while it runs, its ``state`` query. None = unknown id."""
        handle = self._client.get_workflow_handle(workflow_id)
        try:
            info = await handle.describe()
        except RPCError:
            return None
        out: dict = {
            "workflow_id": workflow_id,
            "type": info.workflow_type,
            "status": info.status.name.lower() if info.status else None,
            "started_at": info.start_time.isoformat() if info.start_time else None,
            "closed_at": info.close_time.isoformat() if info.close_time else None,
        }
        if info.status is not None and info.status.name == "RUNNING":
            try:
                out["state"] = await handle.query("state")
            except Exception as exc:  # noqa: BLE001 - a query on a busy worker can time out
                out["state_error"] = str(exc)[:200]
        return out

    async def _notify_reply(self, workflow_id: str) -> bool:
        """Tell a running journey the customer answered on WhatsApp. Never starts one:
        a closed journey (won, lost, junk) just ignores the reply. False = not running."""
        try:
            await self._client.get_workflow_handle(workflow_id).signal(REPLY_SIGNAL)
        except RPCError:
            return False
        return True


async def get_crm_starter(settings: Settings | None = None) -> CrmWorkflowStarter:
    """One Temporal client per process, connected on first use."""
    global _client
    resolved = settings or get_settings()
    async with _lock:
        if _client is None:
            _client = await connect_temporal_client(resolved)
    return CrmWorkflowStarter(_client, resolved)


class LazyCrmStarter:
    """Connects on first use, so an unreachable Temporal surfaces inside routing
    (event kept as 'failed' and retried by the reconciler) instead of failing the request."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings

    async def start_lead_journey(self, lead_id: str) -> str:
        return await (await get_crm_starter(self._settings)).start_lead_journey(lead_id)

    async def signal_lead_journey(self, lead_id: str) -> None:
        await (await get_crm_starter(self._settings)).signal_lead_journey(lead_id)

    async def signal_deal_journey(self, bitrix_deal_id: int) -> str:
        return await (await get_crm_starter(self._settings)).signal_deal_journey(bitrix_deal_id)

    async def notify_lead_reply(self, lead_id: str) -> bool:
        return await (await get_crm_starter(self._settings)).notify_lead_reply(lead_id)

    async def notify_deal_reply(self, bitrix_deal_id: int) -> bool:
        return await (await get_crm_starter(self._settings)).notify_deal_reply(bitrix_deal_id)

    async def wake_lead_journey(self, lead_id: str) -> bool:
        return await (await get_crm_starter(self._settings)).wake_lead_journey(lead_id)

    async def cancel_workflow(self, workflow_id: str) -> bool:
        return await (await get_crm_starter(self._settings)).cancel_workflow(workflow_id)

    async def describe_workflow(self, workflow_id: str) -> dict | None:
        return await (await get_crm_starter(self._settings)).describe_workflow(workflow_id)

    async def start_meeting_notice(self, notice: dict) -> str:
        return await (await get_crm_starter(self._settings)).start_meeting_notice(notice)

    async def start_webinar(self, campaign_id: str, campaign: dict) -> str:
        return await (await get_crm_starter(self._settings)).start_webinar(campaign_id, campaign)

    async def start_email_campaign(self, campaign_id: str, spec: dict) -> str:
        return await (await get_crm_starter(self._settings)).start_email_campaign(campaign_id, spec)
