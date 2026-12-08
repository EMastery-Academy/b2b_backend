from dataclasses import dataclass
from datetime import timedelta
from typing import Any


@dataclass(frozen=True)
class TemporalWorkflowStart:
    workflow: Any
    workflow_id: str
    task_queue: str
    args: tuple[Any, ...] = ()
    id_reuse_policy: str | None = None


@dataclass(frozen=True)
class TemporalSignal:
    workflow_id: str
    signal_name: str
    args: tuple[Any, ...] = ()


@dataclass(frozen=True)
class TemporalRetryPolicyConfig:
    initial_interval: timedelta = timedelta(seconds=1)
    backoff_coefficient: float = 2.0
    maximum_interval: timedelta = timedelta(seconds=30)
    maximum_attempts: int = 5

