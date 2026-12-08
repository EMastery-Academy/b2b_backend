"""OpenTelemetry tracing for the API and the unified worker.

Traces go to the Grafana Alloy agent on the same host (OTLP gRPC, ``alloy:4317`` on the
compose network), which forwards them to Grafana Cloud Tempo. Everything here is a no-op
unless ``OTEL_ENABLED=true``, so local runs and tests never try to export.

Metrics are not exported through OpenTelemetry: the API serves Prometheus metrics on
``/metrics`` (``app.core.metrics``) and the worker exposes the Temporal SDK's own
Prometheus endpoint; Alloy scrapes both.
"""

from __future__ import annotations

import logging
import os
import socket
from typing import Any

from opentelemetry import trace

from app.core.config import Settings, get_settings

logger = logging.getLogger("app.telemetry")

_tracing_ready = False
_instrumented_engines: set[int] = set()

# Probes and scrapes: no value as traces, and they would dominate the volume.
_EXCLUDED_URLS = "/api/v1/health,/metrics,/nginx-health"


def tracing_enabled() -> bool:
    return _tracing_ready


def setup_tracing(settings: Settings | None = None, *, service_name: str | None = None) -> bool:
    """Install the global tracer provider once per process. Returns True when tracing is on."""
    global _tracing_ready
    if _tracing_ready:
        return True
    resolved = settings or get_settings()
    if not resolved.otel_enabled:
        return False
    try:
        from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
            OTLPSpanExporter,
        )
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
        from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased

        resource = Resource.create(
            {
                "service.name": service_name or resolved.otel_service_name,
                "service.namespace": "mastery",
                "service.version": os.environ.get("APP_VERSION") or resolved.app_version,
                "deployment.environment": resolved.environment,
                "host.name": os.environ.get("HOST_NAME") or socket.gethostname(),
            }
        )
        provider = TracerProvider(
            resource=resource,
            sampler=ParentBased(TraceIdRatioBased(resolved.otel_traces_sampler_ratio)),
        )
        provider.add_span_processor(
            BatchSpanProcessor(
                OTLPSpanExporter(endpoint=resolved.otel_exporter_otlp_endpoint, insecure=True),
                max_queue_size=4096,
            )
        )
        trace.set_tracer_provider(provider)
    except Exception:  # noqa: BLE001 - telemetry must never stop the app from starting
        logger.exception("tracing_setup_failed")
        return False
    _tracing_ready = True
    _instrument_clients()
    logger.info(
        "tracing_enabled",
        extra={
            "otel_endpoint": resolved.otel_exporter_otlp_endpoint,
            "sampler_ratio": resolved.otel_traces_sampler_ratio,
        },
    )
    return True


def _instrument_clients() -> None:
    """Outbound HTTP (httpx: Stripe, LLMs, legacy API, Lambda) and Redis."""
    try:
        from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
        from opentelemetry.instrumentation.redis import RedisInstrumentor

        HTTPXClientInstrumentor().instrument()
        RedisInstrumentor().instrument()
    except Exception:  # noqa: BLE001
        logger.exception("client_instrumentation_failed")


def instrument_fastapi(app: Any) -> None:
    if not _tracing_ready:
        return
    try:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

        FastAPIInstrumentor.instrument_app(app, excluded_urls=_EXCLUDED_URLS)
    except Exception:  # noqa: BLE001
        logger.exception("fastapi_instrumentation_failed")


def instrument_sqlalchemy_engine(engine: Any) -> None:
    """Trace queries on one engine (sync ``Engine`` or ``AsyncEngine``).

    Engines are built lazily (``lru_cache``) and imported by name, so patching
    ``create_engine`` globally would miss them; each engine is hooked instead.
    Statement text is recorded (parameters are not), and no SQL comments are added.
    """
    if not _tracing_ready:
        return
    sync_engine = getattr(engine, "sync_engine", engine)
    if id(sync_engine) in _instrumented_engines:
        return
    try:
        from opentelemetry.instrumentation.sqlalchemy import __version__
        from opentelemetry.instrumentation.sqlalchemy.engine import EngineTracer
        from opentelemetry.metrics import get_meter

        tracer = trace.get_tracer("opentelemetry.instrumentation.sqlalchemy", __version__)
        usage = get_meter("opentelemetry.instrumentation.sqlalchemy", __version__).create_up_down_counter(
            "db.client.connections.usage", unit="connections"
        )
        EngineTracer(tracer, sync_engine, usage, enable_commenter=False)
        _instrumented_engines.add(id(sync_engine))
    except Exception:  # noqa: BLE001
        logger.exception("sqlalchemy_instrumentation_failed")


def temporal_interceptors() -> list[Any]:
    """Propagate trace context API -> workflow -> activity (and across worker hosts)."""
    if not _tracing_ready:
        return []
    try:
        from temporalio.contrib.opentelemetry import TracingInterceptor

        return [TracingInterceptor()]
    except Exception:  # noqa: BLE001
        logger.exception("temporal_interceptor_failed")
        return []


def annotate_current_span(**attributes: Any) -> None:
    span = trace.get_current_span()
    if not span.is_recording():
        return
    for key, value in attributes.items():
        if value is not None:
            span.set_attribute(key, value)


def current_trace_ids() -> tuple[str | None, str | None]:
    """(trace_id, span_id) as hex for the active span, or (None, None)."""
    context = trace.get_current_span().get_span_context()
    if not context.is_valid:
        return None, None
    return format(context.trace_id, "032x"), format(context.span_id, "016x")
