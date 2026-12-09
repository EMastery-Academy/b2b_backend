"""FastAPI application factory for the Mastery B2B backend."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.routing import Route

from app.api.v1.router import api_router
from app.core.config import Settings, get_settings, validate_production_secrets
from app.core.database import dispose_async_engine
from app.core.errors import (
    ConflictError,
    DomainError,
    IntegrationUnavailableError,
    NotFoundError,
    ValidationError,
)
from app.core.executors import configure_default_executor, shutdown_default_executor
from app.core.logging import configure_logging
from app.core.metrics import metrics_endpoint
from app.core.middleware import RequestContextMiddleware, SecurityHeadersMiddleware
from app.core.public_cache import PublicResponseCacheMiddleware
from app.core.telemetry import instrument_fastapi, setup_tracing
from app.platform.settings_store import boot_settings_runtime, shutdown_settings_runtime

logger = logging.getLogger(__name__)


def api_docs_are_public(settings: Settings) -> bool:
    """Docs follow the environment; production must opt in explicitly."""
    return settings.is_development or settings.api_docs_enabled


async def _domain_error_handler(request: Request, exc: DomainError) -> JSONResponse:
    """Map domain errors a route did not translate to a 4xx/5xx (never an opaque 500)."""
    if isinstance(exc, NotFoundError):
        status_code = 404
    elif isinstance(exc, ConflictError):
        status_code = 409
    elif isinstance(exc, ValidationError):
        status_code = 422
    elif isinstance(exc, IntegrationUnavailableError):
        status_code = 503
    else:
        status_code = 400
    return JSONResponse(status_code=status_code, content={"detail": str(exc) or "Request failed"})


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    configure_logging()
    configure_default_executor(get_settings())
    # Admin overrides (crm.app_settings) over env; never blocks startup.
    await boot_settings_runtime()
    try:
        yield
    finally:
        await shutdown_settings_runtime()
        await dispose_async_engine()
        await shutdown_default_executor()


def create_app() -> FastAPI:
    settings = get_settings()
    validate_production_secrets(settings)
    docs_enabled = api_docs_are_public(settings)
    if not settings.is_development and "*" in settings.trusted_hosts:
        logger.warning("trusted_hosts_wildcard", extra={"environment": settings.environment})
    setup_tracing(settings)
    application = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        debug=settings.debug,
        lifespan=lifespan,
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
    )
    application.add_exception_handler(DomainError, _domain_error_handler)  # type: ignore[arg-type]
    application.state.api_v1_prefix = settings.api_v1_prefix
    application.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.trusted_hosts)
    # Innermost: served after rate limiting and request logging, before any route runs.
    application.add_middleware(PublicResponseCacheMiddleware, settings=settings)
    application.add_middleware(RequestContextMiddleware, settings=settings)
    if settings.cors_allow_credentials and not settings.cors_credentials_allowed:
        logger.warning("cors_credentials_disabled_for_wildcard_origin")
    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_allow_origins,
        allow_credentials=settings.cors_credentials_allowed,
        allow_methods=settings.cors_allow_methods,
        allow_headers=settings.cors_allow_headers,
        expose_headers=settings.cors_expose_headers,
    )
    # Outermost: hardening headers on every response, rate-limited and errors included.
    application.add_middleware(SecurityHeadersMiddleware)
    application.include_router(api_router, prefix=settings.api_v1_prefix)
    if settings.metrics_enabled:
        # Scraped on the compose network; Nginx answers 404 for it at the edge.
        application.router.routes.append(
            Route("/metrics", endpoint=metrics_endpoint, methods=["GET"], include_in_schema=False)
        )
    instrument_fastapi(application)
    return application


app = create_app()
