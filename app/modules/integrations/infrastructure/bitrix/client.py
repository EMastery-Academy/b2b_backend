"""Async Bitrix24 REST client over an inbound webhook.

The webhook URL contains the credential, so it never appears in logs or exceptions:
errors carry only the REST method name and Bitrix's error code.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Any

import httpx

from app.modules.integrations.domain.errors import CrmError, CrmNotConfigured, CrmRecordNotFound

logger = logging.getLogger("app.crm.bitrix")

# Bitrix answers these when the portal throttles or is briefly unavailable.
_RETRYABLE_ERRORS = frozenset({"QUERY_LIMIT_EXCEEDED", "INTERNAL_SERVER_ERROR", "OPERATION_TIME_LIMIT"})


class BitrixError(CrmError):
    def __init__(self, method: str, code: str, description: str = "", *, retryable: bool = False) -> None:
        super().__init__(f"Bitrix24 {method} failed: {code} {description}".strip())
        self.method = method
        self.code = code
        self.retryable = retryable


class BitrixNotFound(BitrixError, CrmRecordNotFound):
    """``*.get`` of a deleted record: HTTP 400 ``{"error": "", "error_description": "Not found"}``."""

    def __init__(self, method: str) -> None:
        super().__init__(method, "NOT_FOUND", "Not found", retryable=False)


class BitrixNotConfigured(CrmNotConfigured):
    """BITRIX24_WEBHOOK_URL is missing."""


class _RateLimiter:
    """Spaces requests to ``rate`` per second across every caller in the process."""

    def __init__(self, rate: float) -> None:
        self._interval = 1.0 / rate
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self._lock:
            now = time.monotonic()
            delay = self._next - now
            self._next = max(now, self._next) + self._interval
        if delay > 0:
            await asyncio.sleep(delay)


class BitrixClient:
    def __init__(
        self,
        webhook_url: str | None,
        *,
        timeout: float = 20.0,
        requests_per_second: float = 2.0,
        max_attempts: int = 4,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not webhook_url:
            raise BitrixNotConfigured("BITRIX24_WEBHOOK_URL is not configured")
        self._base = webhook_url.rstrip("/") + "/"
        self._timeout = timeout
        self._limiter = _RateLimiter(requests_per_second)
        self._max_attempts = max_attempts
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout, transport=self._transport)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def call(self, method: str, params: dict[str, Any] | None = None, *, retry: bool = True) -> Any:
        """``retry=False`` for calls with side effects that must not repeat (sending an email)."""
        return (await self.call_raw(method, params, retry=retry)).get("result")

    async def call_raw(
        self, method: str, params: dict[str, Any] | None = None, *, retry: bool = True
    ) -> dict[str, Any]:
        """The full response body (``result``, ``total``, ``next``) for paged list methods."""
        attempt = 0
        max_attempts = self._max_attempts if retry else 1
        while True:
            attempt += 1
            try:
                return await self._once(method, params or {})
            except BitrixError as exc:
                if not exc.retryable or attempt >= max_attempts:
                    raise
                error: Exception = exc
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt >= max_attempts:
                    raise BitrixError(method, "NETWORK", type(exc).__name__, retryable=True) from None
                error = exc
            backoff = min(8.0, 0.5 * 2 ** (attempt - 1)) + random.uniform(0, 0.25)
            logger.warning(
                "bitrix_retry",
                extra={"method": method, "attempt": attempt, "error": str(error)[:200], "backoff": backoff},
            )
            await asyncio.sleep(backoff)

    async def _once(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        await self._limiter.wait()
        response = await self._http().post(f"{self._base}{method}.json", json=params)
        try:
            body = response.json()
        except ValueError:
            body = None
        if (
            response.status_code == 400
            and isinstance(body, dict)
            and str(body.get("error_description") or "").strip().lower() == "not found"
            and str(body.get("error") or "").upper() in {"", "NOT_FOUND"}
        ):
            raise BitrixNotFound(method)
        if isinstance(body, dict) and body.get("error"):
            code = str(body["error"])
            retryable = code in _RETRYABLE_ERRORS or response.status_code >= 500
            raise BitrixError(method, code, str(body.get("error_description") or "")[:300], retryable=retryable)
        if response.status_code >= 400 or not isinstance(body, dict):
            raise BitrixError(method, f"HTTP_{response.status_code}", retryable=response.status_code >= 500 or response.status_code == 429)
        return body

    async def list_all(self, method: str, params: dict[str, Any], *, limit: int = 500) -> list[Any]:
        """Follow ``next`` paging of a ``*.list`` method (50 per page) up to ``limit`` rows."""
        rows: list[Any] = []
        start: int | None = 0
        while start is not None and len(rows) < limit:
            body = await self.call_raw(method, {**params, "start": start})
            page = body.get("result") or []
            if isinstance(page, dict):  # tasks.task.list / crm.item.list wrap their rows
                page = next(iter(page.values()), [])
            rows.extend(page)
            start = body.get("next")
        return rows[:limit]


# --------------------------------------------------------------------------- failover

# Errors meaning "this endpoint refused the request before doing anything": the same call can
# safely go to the next endpoint (e.g. the plan blocks inbound webhooks, revoked/expired auth).
ENDPOINT_REFUSALS = frozenset(
    {
        "FEATURE_NOT_AVAILABLE_ON_CURRENT_PLAN",
        "INVALID_CREDENTIALS",
        "NO_AUTH_FOUND",
        "expired_token",
        "invalid_token",
        "WRONG_AUTH_TYPE",
        "PORTAL_DELETED",
        "ACCESS_DENIED",
        "insufficient_scope",
        "HTTP_401",
        "HTTP_403",
        "HTTP_404",
    }
)
# A request that may have reached Bitrix (timeout, 5xx) is only failed over when it is safe to
# repeat (``retry=True`` calls: reads and idempotent writes).
_MAYBE_EXECUTED = frozenset({"NETWORK", "INTERNAL_SERVER_ERROR", "OPERATION_TIME_LIMIT", "QUERY_LIMIT_EXCEEDED"})


class FailoverBitrixClient:
    """Same interface as ``BitrixClient`` over an ordered list of REST endpoints.

    Order: the inbound webhook, then fallbacks such as the support team's Bitrix24 app proxy
    (``.../b24app/rest/<token>/``), which speaks the same REST dialect. An endpoint that refuses
    is skipped for ``cooldown`` seconds so every call doesn't pay for the dead one first.
    """

    def __init__(self, endpoints: list[tuple[str, BitrixClient]], *, cooldown: float = 300.0) -> None:
        if not endpoints:
            raise BitrixNotConfigured("No Bitrix24 endpoint is configured")
        self._endpoints = endpoints
        self._cooldown = cooldown
        self._down_until: dict[str, float] = {}
        self._last_error: dict[str, str] = {}
        self.last_used: str | None = None

    def _order(self) -> list[tuple[str, BitrixClient]]:
        now = time.monotonic()
        up = [item for item in self._endpoints if self._down_until.get(item[0], 0.0) <= now]
        down = [item for item in self._endpoints if item not in up]
        return up + down  # all cooling down: still try, best first

    def status(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        return [
            {
                "endpoint": name,
                "available": self._down_until.get(name, 0.0) <= now,
                "retry_in_seconds": max(0, round(self._down_until.get(name, 0.0) - now)),
                "last_error": self._last_error.get(name),
                "last_used": name == self.last_used,
            }
            for name, _ in self._endpoints
        ]

    async def call(self, method: str, params: dict[str, Any] | None = None, *, retry: bool = True) -> Any:
        return (await self.call_raw(method, params, retry=retry)).get("result")

    async def call_raw(self, method: str, params: dict[str, Any] | None = None, *, retry: bool = True) -> dict[str, Any]:
        order = self._order()
        last: BitrixError | None = None
        for index, (name, client) in enumerate(order):
            try:
                body = await client.call_raw(method, params, retry=retry)
            except BitrixError as exc:
                last = exc
                refused = exc.code in ENDPOINT_REFUSALS
                safe_repeat = retry and (exc.code in _MAYBE_EXECUTED or exc.code.startswith("HTTP_5"))
                if not (refused or safe_repeat) or index == len(order) - 1:
                    raise
                if exc.code != "insufficient_scope":  # a scope gap is per method, not an outage
                    self._down_until[name] = time.monotonic() + self._cooldown
                self._last_error[name] = f"{exc.code} ({method})"
                logger.warning(
                    "bitrix_failover", extra={"endpoint": name, "method": method, "code": exc.code, "next": order[index + 1][0]}
                )
                continue
            self._down_until.pop(name, None)
            self.last_used = name
            return body
        raise last or BitrixNotConfigured("No Bitrix24 endpoint is configured")

    async def list_all(self, method: str, params: dict[str, Any], *, limit: int = 500) -> list[Any]:
        rows: list[Any] = []
        start: int | None = 0
        while start is not None and len(rows) < limit:
            body = await self.call_raw(method, {**params, "start": start})
            page = body.get("result") or []
            if isinstance(page, dict):
                page = next(iter(page.values()), [])
            rows.extend(page)
            start = body.get("next")
        return rows[:limit]

    async def aclose(self) -> None:
        for _, client in self._endpoints:
            await client.aclose()
