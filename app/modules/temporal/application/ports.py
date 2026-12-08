from typing import Any, Protocol

from app.modules.temporal.domain.models import TemporalSignal, TemporalWorkflowStart


class TemporalClientPort(Protocol):
    async def start_workflow(self, command: TemporalWorkflowStart) -> str:
        ...

    async def signal_workflow(self, command: TemporalSignal) -> None:
        ...

    async def execute_workflow(self, command: TemporalWorkflowStart) -> Any:
        ...

