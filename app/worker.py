#!/usr/bin/env python3
"""Unified background worker: every module's Temporal queue and loop in one process.

    python -m app.worker                          # modules from WORKER_MODULES
    python -m app.worker --modules sales,outbox   # explicit subset
    python -m app.worker --modules all            # everything

One Temporal client and one DB pool serve every selected task queue. To move a heavy
module to its own container, run a second copy with a different WORKER_MODULES.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import logging
import os
from collections.abc import Callable, Sequence

from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.core.telemetry import setup_tracing
from app.modules.temporal.infrastructure.runtime import (
    BackgroundTask,
    WorkerSpec,
    run_temporal_workers,
)

# Module name -> import path of the module whose ``SPEC`` describes its Temporal worker.
TEMPORAL_MODULES: dict[str, str] = {
    "sales": "app.modules.sales.worker",
    "marketing": "app.modules.marketing.worker",
}
# Module name -> "module.path:function" of a loop ``async def run(settings, stop)``.
BACKGROUND_MODULES: dict[str, tuple[str, ...]] = {
    "outbox": ("app.platform.outbox:run_outbox_dispatcher",),
    # Local copy of the B2B library's source tables (no Temporal: safe to run on its own).
    "catalog": ("app.modules.catalog.worker:run_catalog_sync",),
}
# Loops that run alongside a Temporal module (its webhook safety nets and pollers).
COMPANION_LOOPS: dict[str, tuple[str, ...]] = {
    "sales": (
        "app.modules.sales.worker:run_reconciler",
        "app.modules.sales.worker:run_whatsapp_poller",
        "app.modules.sales.worker:run_form_notifier",
        "app.modules.sales.worker:run_assessment_deliveries",
        "app.modules.sales.worker:run_b2c_mirror",
    ),
    "marketing": ("app.modules.marketing.worker:run_marketing_reconciler",),
}
ALL_MODULES: tuple[str, ...] = (*TEMPORAL_MODULES, *BACKGROUND_MODULES)


class UnknownWorkerModuleError(ValueError):
    """Raised when WORKER_MODULES names a module that has no worker."""


def parse_modules(raw: str) -> list[str]:
    """Parse a comma list (or ``all``) into known module names, keeping order."""
    names = [part.strip().lower().replace("_", "-") for part in raw.split(",") if part.strip()]
    if names == ["all"]:
        return list(ALL_MODULES)
    unknown = [name for name in names if name not in ALL_MODULES]
    if unknown:
        raise UnknownWorkerModuleError(
            f"Unknown worker module(s): {', '.join(unknown)}. Known: {', '.join(ALL_MODULES)}"
        )
    if not names:
        raise UnknownWorkerModuleError("No worker modules selected.")
    return list(dict.fromkeys(names))


def load_spec(name: str) -> WorkerSpec:
    return importlib.import_module(TEMPORAL_MODULES[name]).SPEC


def _loop(path: str, settings: Settings) -> BackgroundTask:
    module_path, _, attribute = path.partition(":")
    function: Callable = getattr(importlib.import_module(module_path), attribute)

    async def run(stop: asyncio.Event) -> None:
        await function(settings, stop)

    return run


def resolve(names: Sequence[str], settings: Settings) -> tuple[list[WorkerSpec], list[BackgroundTask]]:
    specs = [load_spec(name) for name in names if name in TEMPORAL_MODULES]
    tasks = [
        _loop(path, settings)
        for name in names
        for path in (*BACKGROUND_MODULES.get(name, ()), *COMPANION_LOOPS.get(name, ()))
    ]
    return specs, tasks


async def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--modules", help="Comma list of modules or 'all' (default: WORKER_MODULES).")
    args = parser.parse_args(argv)

    configure_logging()
    setup_tracing(get_settings(), service_name=os.environ.get("OTEL_SERVICE_NAME") or "mastery-b2b-worker")
    settings = get_settings()
    names = parse_modules(args.modules or settings.worker_modules)
    logging.getLogger("app.worker").info("unified_worker_modules", extra={"modules": names})
    specs, tasks = resolve(names, settings)
    # Admin overrides (crm.app_settings) before the workers read settings; never blocks startup.
    from app.platform.settings_store import boot_settings_runtime, shutdown_settings_runtime

    await boot_settings_runtime()
    try:
        await run_temporal_workers(specs, settings=settings, background_tasks=tasks)
    finally:
        await shutdown_settings_runtime()


if __name__ == "__main__":
    asyncio.run(main())
