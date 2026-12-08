"""The event loop's default thread pool: blocking helper work on a bounded pool.

SQL Server calls through aioodbc do **not** use this pool: each async engine owns a
dedicated one (``app.core.database``). What runs here is everything else that is
blocking but not database I/O — WeasyPrint PDFs, the AWS Secrets Manager client,
storage ``head`` calls, settings probes — which used to share one small pool with the
database and could therefore starve queries under load (or be starved by them).

The pool is sized from settings, created once per process and shut down explicitly on
the way out so no thread is left running after the lifespan ends.
"""

from __future__ import annotations

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor

from app.core.config import Settings

logger = logging.getLogger("app.executors")

# Default asyncio/CPython executor size is min(32, cpu_count + 4), i.e. 7 threads on the
# 3-vCPU production hosts. PDF rendering alone can occupy all of them.
_MIN_IO_THREADS = 32
_EXECUTOR: ThreadPoolExecutor | None = None


def io_thread_count(settings: Settings) -> int:
    """Threads for the loop's default executor (explicit setting wins)."""
    if settings.app_io_threads > 0:
        return settings.app_io_threads
    return max(
        _MIN_IO_THREADS,
        settings.database_pool_size + settings.database_max_overflow + 8,
    )


def configure_default_executor(
    settings: Settings, *, thread_name_prefix: str = "app-io"
) -> ThreadPoolExecutor:
    """Install a bounded default executor for ``asyncio.to_thread``/``run_in_executor``.

    Idempotent: the first caller per process wins, so the API lifespan and the worker
    runtime can both call it without replacing a live pool.
    """
    global _EXECUTOR
    if _EXECUTOR is not None and not _EXECUTOR._shutdown:
        return _EXECUTOR

    workers = io_thread_count(settings)
    _EXECUTOR = ThreadPoolExecutor(max_workers=workers, thread_name_prefix=thread_name_prefix)
    asyncio.get_running_loop().set_default_executor(_EXECUTOR)
    logger.info(
        "default_executor_configured",
        extra={"max_workers": workers, "thread_name_prefix": thread_name_prefix},
    )
    return _EXECUTOR


async def shutdown_default_executor(*, timeout: float = 10.0) -> None:
    """Stop the executor this module installed (never blocks the loop longer than timeout)."""
    global _EXECUTOR
    if _EXECUTOR is None:
        return
    loop = asyncio.get_running_loop()
    try:
        await loop.shutdown_default_executor(timeout=timeout)
        logger.info("default_executor_stopped")
    except (TimeoutError, asyncio.TimeoutError):  # pragma: no cover - depends on load
        logger.warning(
            "default_executor_stop_timeout",
            extra={"timeout_seconds": timeout, "detail": "Blocking work is still running."},
        )
    finally:
        _EXECUTOR = None
