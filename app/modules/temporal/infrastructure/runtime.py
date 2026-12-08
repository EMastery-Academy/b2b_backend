"""Shared runtime for module-owned Temporal workers.

Each module that owns Temporal workflows declares a ``WorkerSpec`` (task queue,
workflows, activities) in its ``worker.py``. Production runs every spec in one
process through ``python -m app.worker`` (see ``run_temporal_workers``): one
Temporal client, one DB pool and one settings refresher shared by all queues.
A module's own ``python -m app.modules.<module>.worker`` still runs it alone,
which is handy for local debugging and the e2e harness.
"""

from __future__ import annotations

import asyncio
import logging
import signal
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

from temporalio.runtime import PrometheusConfig, Runtime, TelemetryConfig

from app.core.config import Settings, get_settings
from app.core.database import dispose_async_engine
from app.core.executors import configure_default_executor, shutdown_default_executor
from app.modules.temporal.infrastructure.client import connect_temporal_client
from app.modules.temporal.infrastructure.worker import build_worker

logger = logging.getLogger("app.temporal.runtime")

# A coroutine factory that runs until ``stop`` is set (e.g. the blog SQL queue loop).
BackgroundTask = Callable[[asyncio.Event], Awaitable[None]]


class TemporalWorkerConfigurationError(RuntimeError):
    """Raised when a worker entrypoint has nothing to register."""


@dataclass(frozen=True)
class WorkerSpec:
    """One Temporal task queue and the code that serves it."""

    name: str
    task_queue: Callable[[Settings], str]
    workflows: Sequence[type] = field(default_factory=tuple)
    activities: Sequence[Any] = field(default_factory=tuple)
    # None -> settings.worker_max_concurrent_activities.
    max_concurrent_activities: int | None = None


def _warn_if_database_host_is_container_only(settings: Settings) -> None:
    if settings.database_host in {"mssql_db", "db"} and not Path("/.dockerenv").exists():
        logger.warning(
            "database_host_container_only",
            extra={
                "database_host": settings.database_host,
                "detail": "Resolves inside Docker only; use DATABASE_HOST=127.0.0.1 for host-side runs.",
            },
        )


def _metrics_runtime(settings: Settings) -> Runtime | None:
    """A Temporal runtime that serves SDK metrics (task latency, slots, failures) for Prometheus.

    Grafana Alloy scrapes ``worker:<TEMPORAL_METRICS_PORT>/metrics``. Durations are float
    seconds so histograms line up with the API's ``*_seconds`` metrics.
    """
    port = getattr(settings, "temporal_metrics_port", 0)
    if not port:
        return None
    try:
        return Runtime(
            telemetry=TelemetryConfig(
                metrics=PrometheusConfig(
                    bind_address=f"0.0.0.0:{port}",
                    durations_as_seconds=True,
                ),
                global_tags={"service": "mastery-b2b-worker"},
            )
        )
    except Exception:  # noqa: BLE001 - metrics never stop the worker
        logger.exception("temporal_metrics_runtime_failed")
        return None


def _validate(specs: Sequence[WorkerSpec]) -> None:
    for spec in specs:
        if not spec.workflows and not spec.activities:
            raise TemporalWorkerConfigurationError(
                f"The {spec.name!r} worker has no workflows or activities registered yet."
            )


def _install_stop_handlers(stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(signum, stop.set)
        except (NotImplementedError, RuntimeError):  # non-main thread / Windows
            pass


async def run_temporal_workers(
    specs: Sequence[WorkerSpec],
    *,
    settings: Settings | None = None,
    background_tasks: Sequence[BackgroundTask] = (),
    stop: asyncio.Event | None = None,
) -> None:
    """Run every spec's worker (and optional background loops) in this process.

    All workers share one Temporal client. SIGTERM/SIGINT (or ``stop``) shuts
    them down gracefully. If any worker or background task fails, the others
    are cancelled and the error propagates so the process exits and the
    orchestrator restarts it — a half-alive worker process never keeps running.
    """
    if not specs and not background_tasks:
        raise TemporalWorkerConfigurationError("No worker modules selected.")
    _validate(specs)

    resolved = settings or get_settings()
    stop = stop or asyncio.Event()
    _install_stop_handlers(stop)
    # Blocking helper work (invoice PDFs, secrets, storage) gets a bounded thread pool;
    # DB calls use the per-engine pool from app.core.database instead.
    try:
        configure_default_executor(resolved, thread_name_prefix="worker-io")
    except Exception:  # noqa: BLE001 - thread-pool tuning must never stop a worker
        logger.warning("worker_io_executor_unavailable", exc_info=True)

    logger.info(
        "worker_starting",
        extra={
            "temporal_namespace": resolved.temporal_namespace,
            "database_host": f"{resolved.database_host}:{resolved.database_port}",
            "modules": [spec.name for spec in specs],
        },
    )
    _warn_if_database_host_is_container_only(resolved)

    workers = []
    if specs:
        metrics_runtime = _metrics_runtime(resolved)
        client = (
            await connect_temporal_client(resolved, runtime=metrics_runtime)
            if metrics_runtime is not None
            else await connect_temporal_client(resolved)
        )
        for spec in specs:
            task_queue = spec.task_queue(resolved)
            concurrency = spec.max_concurrent_activities or resolved.worker_max_concurrent_activities
            logger.info(
                "temporal_worker_starting",
                extra={
                    "worker": spec.name,
                    "task_queue": task_queue,
                    "max_concurrent_activities": concurrency,
                },
            )
            workers.append(
                build_worker(
                    client,
                    task_queue=task_queue,
                    workflows=spec.workflows,
                    activities=spec.activities,
                    max_concurrent_activities=concurrency,
                    graceful_shutdown_timeout=timedelta(
                        seconds=resolved.worker_graceful_shutdown_seconds
                    ),
                )
            )

    async def _shutdown_on_stop() -> None:
        await stop.wait()
        logger.info("worker_shutdown_requested")
        await asyncio.gather(*(worker.shutdown() for worker in workers))

    try:
        async with asyncio.TaskGroup() as group:
            for spec, worker in zip(specs, workers, strict=True):
                group.create_task(worker.run(), name=f"temporal-worker:{spec.name}")
            for task in background_tasks:
                group.create_task(task(stop))
            # Only shuts workers down once ``stop`` is set; if a worker crashes
            # first, the TaskGroup cancels this waiter together with the rest.
            group.create_task(_shutdown_on_stop(), name="worker-stop-waiter")
    finally:
        await dispose_async_engine()
        await shutdown_default_executor()


async def run_temporal_worker(
    *,
    worker_name: str,
    task_queue: str,
    workflows: Sequence[type],
    activities: Sequence[Any],
    settings: Settings | None = None,
) -> None:
    """Run a single worker; kept for the per-module ``python -m`` entrypoints."""
    await run_temporal_workers(
        [
            WorkerSpec(
                name=worker_name,
                task_queue=lambda _settings: task_queue,
                workflows=workflows,
                activities=activities,
            )
        ],
        settings=settings,
    )
