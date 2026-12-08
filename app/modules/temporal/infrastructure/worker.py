from collections.abc import Sequence
from datetime import timedelta
from typing import Any

from temporalio.client import Client
from temporalio.worker import Worker


def build_worker(
    client: Client,
    *,
    task_queue: str,
    workflows: Sequence[type],
    activities: Sequence[Any],
    max_concurrent_activities: int | None = None,
    graceful_shutdown_timeout: timedelta = timedelta(),
) -> Worker:
    kwargs: dict[str, Any] = {}
    if max_concurrent_activities is not None:
        kwargs["max_concurrent_activities"] = max_concurrent_activities
    return Worker(
        client,
        task_queue=task_queue,
        workflows=list(workflows),
        activities=list(activities),
        graceful_shutdown_timeout=graceful_shutdown_timeout,
        **kwargs,
    )
