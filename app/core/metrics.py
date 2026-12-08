"""Prometheus metrics for the API, scraped by Grafana Alloy at ``backend:8000/metrics``.

uvicorn runs several worker processes (``WEB_CONCURRENCY``), so the client runs in
multiprocess mode when ``PROMETHEUS_MULTIPROC_DIR`` is set (the Dockerfile sets it and
clears it on start): every process writes its samples to that directory and ``/metrics``
merges them, whichever process answers the scrape. Without the variable (tests, local
``uvicorn --reload``) the default single-process registry is used.

Cardinality budget (Grafana Cloud free tier = 10k active series): labels are bounded.
``route`` is the route *template* (``/api/v1/courses/{slug}``), never the raw path, and
requests that match no route share ``route="unmatched"``.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from contextlib import contextmanager

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Match

# The worker shares the image (and the env var) but not the API's start command that
# creates the directory; make sure it exists before any metric child writes to it.
if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
    os.makedirs(os.environ["PROMETHEUS_MULTIPROC_DIR"], exist_ok=True)

_LATENCY_BUCKETS = (0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)
_SLOW_BUCKETS = (0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 20.0, 40.0, 80.0)

HTTP_REQUESTS = Counter(
    "http_requests_total",
    "HTTP requests answered by the API.",
    ["method", "route", "status_class"],
)
HTTP_REQUEST_DURATION = Histogram(
    "http_request_duration_seconds",
    "Time from request received to response produced (includes rate limiting).",
    ["method", "route"],
    buckets=_LATENCY_BUCKETS,
)
HTTP_REQUESTS_IN_PROGRESS = Gauge(
    "http_requests_in_progress",
    "Requests currently being served.",
    multiprocess_mode="livesum",
)
HTTP_EXCEPTIONS = Counter(
    "http_unhandled_exceptions_total",
    "Requests that raised past every handler (answered 500/503 by the middleware).",
    ["route", "exception"],
)
RATE_LIMITED = Counter(
    "http_rate_limited_total",
    "Requests rejected with 429 by the rate limiter.",
    ["policy"],
)
DB_POOL_CHECKED_OUT = Gauge(
    "db_pool_connections_checked_out",
    "Database connections currently in use.",
    ["pool"],
    multiprocess_mode="livesum",
)
DB_POOL_SIZE = Gauge(
    "db_pool_connections_capacity",
    "Configured pool size plus max overflow, per process.",
    ["pool"],
    multiprocess_mode="livesum",
)

# Business signals (initial set). Keep label values to closed sets.
WEBHOOK_EVENTS = Counter(
    "webhook_events_total",
    "Inbound webhook deliveries.",
    ["provider", "event_type", "outcome"],
)
LLM_REQUEST_DURATION = Histogram(
    "llm_request_duration_seconds",
    "Latency of LLM / embedding calls.",
    ["provider", "operation", "outcome"],
    buckets=_SLOW_BUCKETS,
)
LLM_TOKENS = Counter(
    "llm_tokens_total",
    "Tokens reported by LLM providers.",
    ["provider", "model", "kind"],
)


def multiprocess_enabled() -> bool:
    return bool(os.environ.get("PROMETHEUS_MULTIPROC_DIR"))


def route_template(request: Request) -> str:
    """The matched route's path template; resolved here when routing has not run yet
    (requests rejected by the rate limiter before reaching the router)."""
    app = request.scope.get("app")
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    if isinstance(path, str) and path:
        # Starlette 1.x keeps the included router's prefix out of ``route.path``
        # (it is applied while matching), so restore the same label the app
        # emitted before the upgrade: /health -> /api/v1/health.
        prefix = getattr(getattr(app, "state", None), "api_v1_prefix", "")
        if prefix and not path.startswith(prefix) and request.url.path.startswith(prefix):
            return prefix.rstrip("/") + path
        return path
    router = getattr(app, "router", None)
    for candidate in getattr(router, "routes", ()):
        try:
            match, _ = candidate.matches(request.scope)
        except Exception:  # noqa: BLE001
            continue
        if match == Match.FULL:
            candidate_path = getattr(candidate, "path", None)
            if isinstance(candidate_path, str) and candidate_path:
                return candidate_path
    return "unmatched"


def status_class(status_code: int) -> str:
    return f"{status_code // 100}xx" if 100 <= status_code < 600 else "other"


_last_pool_refresh = 0.0


def observe_request(method: str, route: str, status_code: int, duration_seconds: float) -> None:
    HTTP_REQUESTS.labels(method, route, status_class(status_code)).inc()
    HTTP_REQUEST_DURATION.labels(method, route).observe(duration_seconds)
    # Every uvicorn process keeps its own pool; refresh this process's gauges from the
    # request path (at most once a second) so the merged scrape is never stale for
    # processes that did not answer the scrape itself.
    global _last_pool_refresh
    now = time.monotonic()
    if now - _last_pool_refresh >= 1.0:
        _last_pool_refresh = now
        _refresh_pool_gauges()


def observe_webhook(provider: str, event_type: str, outcome: str) -> None:
    WEBHOOK_EVENTS.labels(provider, event_type or "unknown", outcome).inc()


@contextmanager
def time_llm_call(provider: str, operation: str) -> Iterator[None]:
    started = time.perf_counter()
    outcome = "error"
    try:
        yield
        outcome = "ok"
    finally:
        LLM_REQUEST_DURATION.labels(provider, operation, outcome).observe(time.perf_counter() - started)


def record_llm_tokens(provider: str, model: str | None, *, prompt: int | None, completion: int | None) -> None:
    model_label = model or "unknown"
    if prompt:
        LLM_TOKENS.labels(provider, model_label, "prompt").inc(prompt)
    if completion:
        LLM_TOKENS.labels(provider, model_label, "completion").inc(completion)


def _refresh_pool_gauges() -> None:
    """Read pool usage at scrape time from the engines this process has built."""
    from app.core import database

    engines = []
    if database.get_async_engine.cache_info().currsize:
        engines.append(("primary", database.get_async_engine()))
    if database.get_read_async_engine.cache_info().currsize:
        read_engine = database.get_read_async_engine()
        if not engines or read_engine is not engines[0][1]:
            engines.append(("read", read_engine))
    if database.get_engine.cache_info().currsize:
        engines.append(("sync", database.get_engine()))
    for name, engine in engines:
        pool = getattr(engine, "pool", None)
        if pool is None or not hasattr(pool, "checkedout"):
            continue
        try:
            DB_POOL_CHECKED_OUT.labels(name).set(pool.checkedout())
            DB_POOL_SIZE.labels(name).set(pool.size() + max(getattr(pool, "_max_overflow", 0), 0))
        except Exception:  # noqa: BLE001 - a metrics scrape never fails the request
            continue


def render_latest() -> tuple[bytes, str]:
    _refresh_pool_gauges()
    if multiprocess_enabled():
        from prometheus_client import multiprocess

        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)
        return generate_latest(registry), CONTENT_TYPE_LATEST
    from prometheus_client import REGISTRY

    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST


async def metrics_endpoint(_request: Request) -> Response:
    body, content_type = render_latest()
    return Response(content=body, media_type=content_type)
