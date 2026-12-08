import logging
import time
from collections.abc import Awaitable, Callable

from fastapi import Request, Response
from starlette.datastructures import MutableHeaders
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core import metrics
from app.core.config import Settings
from app.core.rate_limiting import RateLimitPolicy, RedisRateLimiter, create_redis_client
from app.core.request_context import (
    RequestTrace,
    build_client_context,
    request_trace,
    valid_or_new_request_id,
)
from app.core.telemetry import annotate_current_span


logger = logging.getLogger("app.request")

# Scrapes and probes: not counted, not logged, never rate limited.
_UNOBSERVED_PATHS = frozenset({"/metrics"})


class SecurityHeadersMiddleware:
    """Add browser hardening headers to every HTTP response.

    A pure ASGI middleware (not BaseHTTPMiddleware) so streamed responses are
    not buffered. CORS headers are set with setdefault and are never overwritten.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.setdefault("X-Content-Type-Options", "nosniff")
                headers.setdefault("X-Frame-Options", "DENY")
                headers.setdefault("Referrer-Policy", "no-referrer")
                headers.setdefault(
                    "Permissions-Policy",
                    "camera=(), microphone=(), geolocation=()",
                )
            await send(message)

        await self.app(scope, receive, send_with_headers)


def _error_response(exc: Exception) -> Response:
    # Pool exhaustion is overload, not a bug: tell clients (and the ALB) to retry shortly.
    if type(exc).__name__ == "TimeoutError" and type(exc).__module__.startswith("sqlalchemy"):
        return JSONResponse(
            status_code=503,
            content={"detail": "Service temporarily busy, please retry"},
            headers={"Retry-After": "2"},
        )
    return JSONResponse(status_code=500, content={"detail": "Internal Server Error"})


class RequestContextMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, *, settings: Settings) -> None:  # type: ignore[no-untyped-def]
        super().__init__(app)
        self._settings = settings
        self._redis = create_redis_client(settings.redis_url)
        self._rate_limiter = RedisRateLimiter(self._redis)
        if "*" in settings.trusted_proxy_ips and not settings.is_development:
            logger.warning(
                "trusted_proxy_ips_wildcard",
                extra={
                    "detail": (
                        "TRUSTED_PROXY_IPS=* lets clients spoof X-Forwarded-For and rotate "
                        "their rate-limit bucket; set the real proxy addresses in production."
                    )
                },
            )

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        if request.url.path in _UNOBSERVED_PATHS:
            return await call_next(request)
        started_at = time.perf_counter()
        request.state.request_started_at = started_at
        request_id = valid_or_new_request_id(request.headers.get("x-request-id"))
        request.state.request_id = request_id
        context = build_client_context(
            request,
            request_id=request_id,
            fingerprint_header=self._settings.client_fingerprint_header,
            hash_secret=self._settings.behavior_audit_secret,
            trusted_proxies=self._settings.trusted_proxy_ips,
        )
        request.state.client_context = context
        trace_token = request_trace.set(
            RequestTrace(
                request_id=request_id,
                ip_hash=context.ip_hash,
                fingerprint_hash=context.fingerprint_hash,
                user_agent_hash=context.user_agent_hash,
                method=request.method,
                path=request.url.path,
            )
        )

        annotate_current_span(**{"mastery.request_id": request_id})
        metrics.HTTP_REQUESTS_IN_PROGRESS.inc()
        try:
            rate_limited_response = await self._rate_limit(request, context)
            if rate_limited_response is not None:
                metrics.RATE_LIMITED.labels(
                    self._policy_for_path(request.url.path, request.method).name
                ).inc()
                self._log_request(request, rate_limited_response.status_code, started_at, context)
                rate_limited_response.headers["X-Request-ID"] = request_id
                return rate_limited_response

            try:
                response = await call_next(request)
            except Exception as exc:
                duration_ms = int((time.perf_counter() - started_at) * 1000)
                logger.exception(
                    "request_failed",
                    extra={
                        "request_id": request_id,
                        "method": request.method,
                        "path": request.url.path,
                        "duration_ms": duration_ms,
                        "fingerprint_hash": context.fingerprint_hash,
                        "client_ip": context.client_ip,
                    },
                )
                # Answer here instead of re-raising: uvicorn otherwise prints the same exception
                # again as a ~300-line plain-text exception-group traceback per failed request,
                # which under load (860 failures -> ~260k log lines) cost CPU the tasks lacked.
                metrics.HTTP_EXCEPTIONS.labels(metrics.route_template(request), type(exc).__name__).inc()
                response = _error_response(exc)
                response.headers["X-Request-ID"] = request_id
                self._log_request(request, response.status_code, started_at, context)
                return response

            response.headers["X-Request-ID"] = request_id
            self._log_request(request, response.status_code, started_at, context)
            return response
        finally:
            metrics.HTTP_REQUESTS_IN_PROGRESS.dec()
            request_trace.reset(trace_token)

    async def _rate_limit(self, request: Request, context) -> Response | None:  # type: ignore[no-untyped-def]
        if not self._settings.rate_limit_enabled or self._is_rate_limit_exempt(request):
            return None

        policy = self._policy_for_path(request.url.path, request.method)
        primary_identifiers = [f"fp:{context.fingerprint_hash}"]
        if context.customer_id:
            primary_identifiers.append(f"customer:{context.customer_id}")
        ip_policy = RateLimitPolicy(
            f"{policy.name}:ip",
            policy.per_minute * self._settings.rate_limit_ip_multiplier,
            policy.per_hour * self._settings.rate_limit_ip_multiplier,
        )

        try:
            primary_result = await self._rate_limiter.check(
                policy=policy, identifiers=primary_identifiers
            )
            ip_result = await self._rate_limiter.check(
                policy=ip_policy, identifiers=[f"ip:{context.ip_hash}"]
            )
        except Exception:
            logger.exception("rate_limit_store_unavailable", extra={"request_id": context.request_id})
            return None

        result = primary_result if not primary_result.allowed else ip_result
        if result.allowed:
            return None
        return JSONResponse(
            status_code=429,
            content={"detail": "Too many requests"},
            headers={"Retry-After": str(result.retry_after or 60)},
        )

    def _policy_for_path(self, path: str, method: str = "GET") -> RateLimitPolicy:
        write = method not in ("GET", "HEAD", "OPTIONS")
        # Provider webhooks are authenticated (token / HMAC) and retried by the sender; a burst
        # of stage changes must not be throttled into lost events.
        if "/webhooks/" in path:
            return RateLimitPolicy(
                "webhook",
                self._settings.rate_limit_default_per_minute * 5,
                self._settings.rate_limit_default_per_hour * 5,
            )
        # Landing-page intake: leads, known visitors, browser forms.
        if write and path.startswith(("/api/v1/crm/leads", "/api/v1/crm/visitors", "/api/v1/crm/forms")):
            return RateLimitPolicy(
                "intake",
                self._settings.rate_limit_intake_per_minute,
                self._settings.rate_limit_intake_per_hour,
            )
        if path.startswith("/api/v1/identity/") and write:
            return RateLimitPolicy(
                "sensitive",
                self._settings.rate_limit_sensitive_per_minute,
                self._settings.rate_limit_sensitive_per_hour,
            )
        if path.startswith("/api/v1/b2b/"):
            return RateLimitPolicy(
                "catalog",
                self._settings.rate_limit_catalog_per_minute,
                self._settings.rate_limit_catalog_per_hour,
            )
        return RateLimitPolicy(
            "default",
            self._settings.rate_limit_default_per_minute,
            self._settings.rate_limit_default_per_hour,
        )

    @staticmethod
    def _is_rate_limit_exempt(request: Request) -> bool:
        return request.url.path.startswith("/api/v1/health")

    @staticmethod
    def _log_request(request: Request, status_code: int, started_at: float, context) -> None:  # type: ignore[no-untyped-def]
        elapsed = time.perf_counter() - started_at
        duration_ms = int(elapsed * 1000)
        route = metrics.route_template(request)
        metrics.observe_request(request.method, route, status_code, elapsed)
        if context.customer_id:
            annotate_current_span(**{"mastery.customer_id": str(context.customer_id)})
        logger.info(
            "request_completed",
            extra={
                "request_id": context.request_id,
                "method": request.method,
                "path": request.url.path,
                "route": route,
                "status_code": status_code,
                "duration_ms": duration_ms,
                "fingerprint_hash": context.fingerprint_hash,
                "fingerprint_source": context.fingerprint_source,
                "client_ip": context.client_ip,
                "customer_id": context.customer_id,
            },
        )
