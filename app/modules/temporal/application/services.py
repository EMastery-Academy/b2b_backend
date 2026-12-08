from typing import Any

from app.modules.temporal.application.ports import TemporalClientPort
from app.modules.temporal.domain.models import TemporalSignal, TemporalWorkflowStart


class DurableWorkflowService:
    def __init__(self, temporal_client: TemporalClientPort) -> None:
        self._temporal_client = temporal_client

    async def start(self, command: TemporalWorkflowStart) -> str:
        return await self._temporal_client.start_workflow(command)

    async def signal(self, command: TemporalSignal) -> None:
        await self._temporal_client.signal_workflow(command)

    async def execute(self, command: TemporalWorkflowStart) -> Any:
        return await self._temporal_client.execute_workflow(command)

