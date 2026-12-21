"""Database engines, connection pooling and session lifecycles.

One engine per process (``lru_cache``) and one pooled connection per unit of work:

* Open async sessions with a context manager — ``async with async_session_factory()``
  or ``async with session_scope()``. ``close()`` returns the connection to the pool and
  the context manager runs it even when the task is cancelled. A session that is only
  dropped keeps its connection checked out until the GC collects it, which is what
  produces ``The garbage collector is trying to clean up non-checked-in connection``
  from SQLAlchemy followed by ``Unclosed connection`` from aioodbc. ``get_async_session``
  exists for FastAPI ``Depends`` only; plain coroutines (Temporal activities, workers,
  CLI) must not iterate it.
* ``mssql+aioodbc`` runs every blocking ODBC call on a thread pool. Each engine owns a
  dedicated, bounded pool sized from the connection pool, so a burst of PDF rendering or
  secrets I/O can never starve database calls (or the reverse). It is shut down together
  with the engine by :func:`dispose_engine` / :func:`dispose_async_engine`.
* The pool guard records every checkout: it warns about sessions that hold a connection
  for too long and, when a leaked connection is collected by the GC, it logs the checkout
  site so a one-line warning becomes an actionable stack trace.
"""

from __future__ import annotations

import asyncio
import logging
import time
import traceback
from collections.abc import AsyncGenerator, AsyncIterator, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlmodel import Session, create_engine
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import Settings, get_settings
from app.core.telemetry import instrument_sqlalchemy_engine

logger = logging.getLogger("app.db.pool")

_MSSQL_ASYNC_DRIVER = "mssql+aioodbc"
# Bounds of the per-engine DB thread pool: never smaller than the pool it feeds.
_MIN_DB_THREADS = 2
_MAX_TRACKED_CHECKOUTS = 64

# engine.sync_engine identity -> dedicated aioodbc thread pool (mssql+aioodbc only).
_EXECUTORS: dict[int, ThreadPoolExecutor] = {}
# Engines that already have pool listeners attached (build_async_engine is not cached).
_GUARDED_ENGINES: set[int] = set()
# connection record identity -> checkout details, for the slow/leak reports.
_CHECKOUTS: dict[int, "_Checkout"] = {}
_EXECUTOR_SEQUENCE = 0
_LEAK_REPORTER_INSTALLED = False


_AIOODBC_CLOSE_PATCHED = False


def _patch_aioodbc_close() -> None:
    """Make ``aioodbc.Connection.close`` drop its handle even when closing fails.

    aioodbc 0.5 clears ``_conn`` only after ``pyodbc.Connection.close`` returns. When the
    close raises (RDS already dropped the socket) or the awaiting task is cancelled, the
    handle stays set and ``__del__`` later logs ``Unclosed connection`` through the loop's
    exception handler, although SQLAlchemy had already discarded the connection. Its
    aioodbc adapter has no ``terminate()``, so invalidating a dead connection always goes
    through this ``close()``.

    Detaching the handle first keeps ``close()`` idempotent; the executor still runs the
    blocking close to completion (a cancelled await does not stop the thread), and a
    handle whose close failed is freed by pyodbc when it is collected.
    """
    global _AIOODBC_CLOSE_PATCHED
    if _AIOODBC_CLOSE_PATCHED:
        return
    try:
        from aioodbc.connection import Connection
    except ImportError:  # pragma: no cover - aioodbc is only needed for SQL Server
        return

    async def close(self: Any) -> None:
        conn = self._conn
        if conn is None:
            return
        self._conn = None
        await self._execute(conn.close)

    Connection.close = close  # type: ignore[method-assign]
    _AIOODBC_CLOSE_PATCHED = True


@dataclass
class _Checkout:
    """One connection that is checked out and has not been checked in yet."""

    engine: str
    engine_key: int
    task: str
    started: float
    stack: str | None = None
    warned: bool = False
    reported: bool = False


# --------------------------------------------------------------------------- helpers


def _engine_label(engine: AsyncEngine | Engine) -> str:
    return engine.url.render_as_string(hide_password=True)


def _current_task() -> Any:
    try:
        return asyncio.current_task()
    except RuntimeError:  # no running loop (sync checkout during startup/tests)
        return None


def _current_task_name() -> str:
    task = _current_task()
    return task.get_name() if task is not None else "sync"


def _checkout_traceback() -> str:
    """The greenlet stack plus the async caller's frames (the call site worth fixing)."""
    parts = [
        "greenlet (SQLAlchemy checkout):\n",
        "".join(traceback.format_stack(limit=40)),
    ]
    task = _current_task()
    frames = task.get_stack() if task is not None else []
    if frames:
        parts.append("async caller (task stack):\n")
        parts.extend(
            "".join(traceback.format_list(traceback.extract_stack(frame, limit=1)))
            for frame in frames
        )
    return "".join(parts)[:8000]


def _pool_kwargs(settings: Settings, url: str) -> dict[str, Any]:
    """Pool options shared by the sync and async engines.

    ``pool_pre_ping`` absorbs the connections RDS closes while idle; ``pool_recycle``
    replaces them before that; ``pool_use_lifo`` keeps the idle tail short. On SQL Server
    the return-to-pool reset is done by :func:`_install_mssql_reset` (rollback plus
    ``sp_reset_connection``); elsewhere it is SQLAlchemy's default rollback made explicit.
    """
    kwargs: dict[str, Any] = {"pool_pre_ping": True}
    if make_url(url).get_backend_name() == "sqlite":
        return kwargs
    kwargs.update(
        pool_size=settings.database_pool_size,
        max_overflow=settings.database_max_overflow,
        pool_recycle=settings.database_pool_recycle_seconds,
        pool_timeout=settings.database_pool_timeout_seconds,
        pool_use_lifo=settings.database_pool_use_lifo,
        # mssql: the "reset" listener rolls back itself (see _install_mssql_reset).
        pool_reset_on_return=None if _is_mssql(url) else "rollback",
    )
    return kwargs


def _is_mssql(url: str) -> bool:
    return make_url(url).get_backend_name() == "mssql"


def _install_mssql_reset(engine: Engine) -> None:
    """Clear SQL Server session state before a connection goes back to the pool.

    Raw batches run ``SET NOCOUNT ON`` / ``SET XACT_ABORT ON``, and those settings
    outlive the batch on that connection. With NOCOUNT left on, the driver reports a
    rowcount of -1 for every later UPDATE on the connection, and the ORM raises
    ``StaleDataError: ... expected to update 1 row(s); -1 were matched`` (seen at
    sign-in in production, 2026-11-25). ``sp_reset_connection`` restores the default
    SET options and drops temp tables, as ODBC driver pooling would. Recipe:
    https://docs.sqlalchemy.org/en/20/dialects/mssql.html#mssql-reset-on-return
    """

    @event.listens_for(engine, "reset")
    def _reset_mssql(dbapi_connection: Any, connection_record: Any, reset_state: Any) -> None:
        if not reset_state.terminate_only:
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("{call sys.sp_reset_connection}")
            finally:
                cursor.close()
        # Tell the DBAPI too, so it does not think a transaction is still open.
        dbapi_connection.rollback()


def _new_io_executor(settings: Settings) -> ThreadPoolExecutor:
    """Dedicated aioodbc thread pool: one thread per pooled connection, plus headroom.

    The extra two threads let ``engine.dispose()`` close connections while every pooled
    connection is still busy with a blocking ODBC call (close runs on this pool too).
    """
    global _EXECUTOR_SEQUENCE
    _EXECUTOR_SEQUENCE += 1
    threads = settings.database_io_threads or (
        settings.database_pool_size + settings.database_max_overflow + 2
    )
    return ThreadPoolExecutor(
        max_workers=max(_MIN_DB_THREADS, threads),
        thread_name_prefix=f"db-io-{_EXECUTOR_SEQUENCE}",
    )


def _connect_args(
    settings: Settings, url: str, *, executor: ThreadPoolExecutor | None = None
) -> dict[str, Any]:
    """Driver arguments: login timeout, and the dedicated thread pool for aioodbc."""
    parsed = make_url(url)
    if parsed.get_backend_name() == "postgresql":
        # PgBouncer in transaction mode: no server-side prepared statements.
        return {"prepare_threshold": None}
    if parsed.get_backend_name() != "mssql":
        return {}
    args: dict[str, Any] = {}
    if settings.database_connect_timeout_seconds:
        args["timeout"] = settings.database_connect_timeout_seconds
    if executor is not None and parsed.drivername == _MSSQL_ASYNC_DRIVER:
        # aioodbc runs each blocking call of a connection on this pool
        # (aioodbc.Connection(executor=...)), so DB work never competes with
        # asyncio.to_thread work such as PDF rendering.
        args["executor"] = executor
    return args


def pool_snapshot(engine: AsyncEngine | Engine) -> dict[str, int]:
    """Current pool counters, safe for engines whose pool has no queue (sqlite)."""
    pool = getattr(engine, "sync_engine", engine).pool

    def counter(name: str) -> int:
        getter = getattr(pool, name, None)
        if not callable(getter):
            return 0
        try:
            return int(getter())
        except Exception:  # noqa: BLE001 - a snapshot never fails a caller
            return 0

    return {
        "size": counter("size"),
        "checked_out": counter("checkedout"),
        "checked_in": counter("checkedin"),
        "overflow": counter("overflow"),
    }


def pool_states() -> dict[str, dict[str, int]]:
    """Pool snapshot for every engine this process built (for logs and dashboards)."""
    states: dict[str, dict[str, int]] = {}
    if get_engine.cache_info().currsize:
        states["sync"] = pool_snapshot(get_engine())
    if get_async_engine.cache_info().currsize:
        states["primary"] = pool_snapshot(get_async_engine())
    if get_read_async_engine.cache_info().currsize:
        read_engine = get_read_async_engine()
        if get_async_engine.cache_info().currsize == 0 or read_engine is not get_async_engine():
            states["read"] = pool_snapshot(read_engine)
    return states


def tracked_checkouts() -> list[dict[str, Any]]:
    """Diagnostics: connections still checked out, oldest first (the leak candidates)."""
    now = time.monotonic()
    return [
        {
            "engine": checkout.engine,
            "task": checkout.task,
            "seconds": round(now - checkout.started, 1),
            "stack": checkout.stack,
        }
        for checkout in sorted(list(_CHECKOUTS.values()), key=lambda item: item.started)
    ]


# ----------------------------------------------------------------------- pool guard


def _format_checkouts(*, only_unreported: bool = True, limit: int = 8) -> str:
    """Describe the connections that are still checked out, oldest first."""
    now = time.monotonic()
    # Snapshot the dict: a GC'd object can be finalized on a worker thread.
    pending = [
        checkout
        for checkout in list(_CHECKOUTS.values())
        if not (only_unreported and checkout.reported)
    ]
    if not pending:
        return "no unreported checkouts tracked"
    lines: list[str] = []
    for checkout in sorted(pending, key=lambda item: item.started)[:limit]:
        checkout.reported = True
        lines.append(
            f"- task={checkout.task} engine={checkout.engine} "
            f"held={now - checkout.started:.1f}s"
        )
        if checkout.stack:
            lines.append("".join(f"    {line}" for line in checkout.stack.splitlines(True)))
    return "\n".join(lines)


class _LeakReporter(logging.Handler):
    """Turns SQLAlchemy's GC warning into a report with the checkout call site."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if "non-checked-in connection" not in record.getMessage():
                return
        except Exception:  # noqa: BLE001 - never break logging
            return
        logger.error(
            "db_connection_dropped_by_gc",
            extra={
                "checked_out": len(_CHECKOUTS),
                "checkouts": _format_checkouts(),
                "detail": (
                    "A session was garbage-collected without close(); its aioodbc "
                    "connection could not be returned to the pool. Open sessions with "
                    "'async with async_session_factory()' or 'async with session_scope()'."
                ),
            },
        )


def _install_leak_reporter() -> None:
    global _LEAK_REPORTER_INSTALLED
    if _LEAK_REPORTER_INSTALLED:
        return
    logging.getLogger("sqlalchemy.pool").addHandler(_LeakReporter())
    _LEAK_REPORTER_INSTALLED = True


def _warn_slow_checkouts(threshold_seconds: float) -> None:
    if not _CHECKOUTS:
        return
    now = time.monotonic()
    for checkout in list(_CHECKOUTS.values()):
        if checkout.warned:
            continue
        held = now - checkout.started
        if held < threshold_seconds:
            continue
        checkout.warned = True
        logger.warning(
            "db_connection_held_too_long",
            extra={
                "engine": checkout.engine,
                "task": checkout.task,
                "seconds": round(held, 1),
                "threshold_seconds": threshold_seconds,
                "checkout_stack": checkout.stack,
            },
        )


def _install_pool_guard(engine: AsyncEngine, settings: Settings) -> None:
    """Track checkouts on one engine: slow sessions and GC'd connections."""
    key = id(engine.sync_engine)
    if key in _GUARDED_ENGINES:
        return
    _GUARDED_ENGINES.add(key)
    _install_leak_reporter()

    label = _engine_label(engine)
    capture_stack = settings.database_connection_traceback
    threshold = settings.database_slow_checkout_warning_seconds
    sync_engine = engine.sync_engine

    @event.listens_for(sync_engine, "checkout")
    def _on_checkout(dbapi_connection: Any, connection_record: Any, proxy: Any) -> None:
        if len(_CHECKOUTS) >= _MAX_TRACKED_CHECKOUTS:
            _CHECKOUTS.pop(next(iter(_CHECKOUTS)), None)
        _CHECKOUTS[id(connection_record)] = _Checkout(
            engine=label,
            engine_key=key,
            task=_current_task_name(),
            started=time.monotonic(),
            stack=_checkout_traceback() if capture_stack else None,
        )
        _warn_slow_checkouts(threshold)

    @event.listens_for(sync_engine, "checkin")
    def _on_checkin(dbapi_connection: Any, connection_record: Any) -> None:
        checkout = _CHECKOUTS.pop(id(connection_record), None)
        if checkout is None:
            return
        held = time.monotonic() - checkout.started
        if held >= threshold and not checkout.warned:
            logger.warning(
                "db_connection_released_slowly",
                extra={
                    "engine": label,
                    "task": checkout.task,
                    "seconds": round(held, 1),
                    "threshold_seconds": threshold,
                },
            )


def _forget_engine(engine_key: int) -> None:
    _GUARDED_ENGINES.discard(engine_key)
    record_ids = [
        record_id
        for record_id, item in list(_CHECKOUTS.items())
        if item.engine_key == engine_key
    ]
    for record_id in record_ids:
        _CHECKOUTS.pop(record_id, None)


# --------------------------------------------------------------------------- engines


@lru_cache
def get_engine() -> Engine:
    settings = get_settings()
    return build_engine(settings)


def build_engine(settings: Settings) -> Engine:
    """Sync engine (pyodbc): startup preloads, health checks and legacy mirror jobs."""
    url = settings.sqlalchemy_database_url
    engine = create_engine(
        url,
        echo=settings.database_echo,
        connect_args=_connect_args(settings, url),
        **_pool_kwargs(settings, url),
    )
    if _is_mssql(url):
        _install_mssql_reset(engine)
    instrument_sqlalchemy_engine(engine)
    return engine


@lru_cache
def get_async_engine() -> AsyncEngine:
    settings = get_settings()
    return build_async_engine(settings)


@lru_cache
def get_read_async_engine() -> AsyncEngine:
    """Engine for read-only routes: DATABASE_READ_HOST when set, else the primary engine."""
    settings = get_settings()
    read_url = settings.sqlalchemy_async_read_database_url
    if read_url is None:
        return get_async_engine()
    return build_async_engine(settings, url=read_url)


def build_async_engine(settings: Settings, *, url: str | None = None) -> AsyncEngine:
    """Async engine with a tuned pool and (for aioodbc) its own DB thread pool."""
    url = url or settings.sqlalchemy_async_database_url
    executor: ThreadPoolExecutor | None = None
    if make_url(url).drivername == _MSSQL_ASYNC_DRIVER:
        _patch_aioodbc_close()
        executor = _new_io_executor(settings)
    try:
        engine = create_async_engine(
            url,
            echo=settings.database_echo,
            connect_args=_connect_args(settings, url, executor=executor),
            **_pool_kwargs(settings, url),
        )
    except BaseException:
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)
        raise
    if executor is not None:
        _EXECUTORS[id(engine.sync_engine)] = executor
    if _is_mssql(url):
        _install_mssql_reset(engine.sync_engine)
    instrument_sqlalchemy_engine(engine)
    _install_pool_guard(engine, settings)
    logger.info(
        "db_engine_created",
        extra={
            "engine": _engine_label(engine),
            "pool": pool_snapshot(engine),
            "db_threads": executor._max_workers if executor is not None else 0,
        },
    )
    return engine


# -------------------------------------------------------------------------- sessions


def get_session() -> Generator[Session, None, None]:
    """FastAPI dependency for the sync engine."""
    with Session(get_engine()) as session:
        yield session


def async_session_factory(engine: AsyncEngine | None = None) -> AsyncSession:
    """A session bound to the shared engine.

    Always open it with a context manager::

        async with async_session_factory() as session:
            ...

    The context manager closes the session (and returns the connection) even when the
    task is cancelled; a bare ``session = async_session_factory()`` leaks a checkout.
    """
    return AsyncSession(engine or get_async_engine())


@asynccontextmanager
async def session_scope(
    *, engine: AsyncEngine | None = None, read_only: bool = False
) -> AsyncIterator[AsyncSession]:
    """Session for one unit of work, always closed on exit.

    Prefer this in non-HTTP code (activities, workers, CLI): unlike a dependency-style
    async generator it is closed deterministically on cancellation and exceptions.
    Writes are the caller's job — commit explicitly, or use ``session.begin()``.
    """
    resolved = engine or (get_read_async_engine() if read_only else get_async_engine())
    session = AsyncSession(resolved)
    async with session:
        yield session


async def get_async_session() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency. Do not iterate this in plain coroutines — use session_scope()."""
    async with AsyncSession(get_async_engine()) as session:
        yield session


async def get_read_async_session() -> AsyncGenerator[AsyncSession, None]:
    """Session for read-only routes (catalog browse, search options).

    Never write through it: on a replica the write fails, and right after a write the
    replica may still serve the old row.
    """
    async with AsyncSession(get_read_async_engine()) as session:
        yield session


# ------------------------------------------------------------------------- shutdown


async def dispose_engine(engine: AsyncEngine) -> None:
    """Close every pooled connection, then stop the engine's DB threads."""
    key = id(engine.sync_engine)
    label = _engine_label(engine)
    snapshot = pool_snapshot(engine)
    leaked = _format_checkouts() if snapshot["checked_out"] else ""
    try:
        await engine.dispose()
    finally:
        executor = _EXECUTORS.pop(key, None)
        if executor is not None:
            # wait=False: a stuck ODBC call must not hang shutdown. The interpreter joins
            # the (non-daemon) threads at exit, and dispose() has already closed the pool.
            executor.shutdown(wait=False, cancel_futures=True)
        _forget_engine(key)
    if leaked:
        logger.warning(
            "db_engine_disposed_with_open_connections",
            extra={"engine": label, "pool": snapshot, "checkouts": leaked},
        )
    else:
        logger.info("db_engine_disposed", extra={"engine": label, "pool": snapshot})


async def dispose_async_engine() -> None:
    """Dispose every engine this process built (idempotent; safe on a shutdown path)."""
    engines: list[AsyncEngine] = []
    if get_read_async_engine.cache_info().currsize:
        engines.append(get_read_async_engine())
    if get_async_engine.cache_info().currsize:
        primary = get_async_engine()
        if all(primary is not engine for engine in engines):
            engines.append(primary)
    for engine in engines:
        await dispose_engine(engine)
    if get_engine.cache_info().currsize:
        get_engine().dispose()
