"""Start and cancel marketing automations on Temporal (queue ``TEMPORAL_MARKETING_TASK_QUEUE``).

Ids: ``crm-mkt-{automation}-{email key}[-{ref}]`` (built-in automations) and
``crm-flow-{flow id}-{email key}[-{yyyymm}]`` (custom flows); prefixes kept from the B2C backend.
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


class MarketingStarter:
    def __init__(self, client: Client, settings: Settings) -> None:
        self._client = client
        self._queue = settings.temporal_marketing_task_queue

    async def start_marketing(self, workflow_id: str, spec: dict) -> str:
        """One automation run per contact (a finished or stopped run is not restarted)."""
        from app.modules.marketing.workflows.marketing_workflow import MarketingAutomationWorkflow

        try:
            await self._client.start_workflow(
                MarketingAutomationWorkflow.run,
                spec,
                id=workflow_id,
                task_queue=self._queue,
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
            )
        except WorkflowAlreadyStartedError:
            pass
        return workflow_id

    async def start_flow(self, workflow_id: str, spec: dict) -> str:
        """One custom flow run per contact (and month, for monthly re-entry)."""
        from app.modules.marketing.workflows.flow_workflow import FlowRunWorkflow

        try:
            await self._client.start_workflow(
                FlowRunWorkflow.run,
                spec,
                id=workflow_id,
                task_queue=self._queue,
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE_FAILED_ONLY,
            )
        except WorkflowAlreadyStartedError:
            pass
        return workflow_id

    async def signal_flow(self, workflow_id: str, event: dict) -> bool:
        """Deliver an occurrence to a running flow (answers its wait_event steps)."""
        try:
            await self._client.get_workflow_handle(workflow_id).signal("occurred", event)
        except RPCError:
            return False
        return True

    async def cancel_marketing(self, workflow_id: str) -> bool:
        try:
            await self._client.get_workflow_handle(workflow_id).signal("cancel")
        except RPCError:
            return False
        return True


async def get_marketing_starter(settings: Settings | None = None) -> MarketingStarter:
    """One Temporal client per process, connected on first use."""
    global _client
    resolved = settings or get_settings()
    async with _lock:
        if _client is None:
            _client = await connect_temporal_client(resolved)
    return MarketingStarter(_client, resolved)
