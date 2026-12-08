"""Shared Redis cache for public, caller-independent catalog GET responses.

Every visitor gets the same body from the endpoints listed in ``CACHEABLE_ROUTES``
(nothing there reads the customer, cookies or fingerprint), so one Redis entry
serves everyone. Without this, the header menu (15–29 s in prod logs), the landing
page and the card grids ran heavy SQL on every page view and starved the DB pool.

Behaviour:
* Key = cache version + path + sorted query string. Only 200 JSON responses are stored.
* Fresh for ``ttl`` seconds, then kept ``stale`` more seconds. A stale hit is served
  while exactly one request (Redis ``SET NX`` lock) refreshes it, so an expiring key
  never sends a burst of identical queries to the database.
* Any successful admin write (non-GET 2xx under ``/api/v1/admin/``) bumps the
  version, so catalog edits show up immediately. The TTL covers worker-driven
  changes such as the legacy catalog sync. Handlers that tell the storefront to
  refresh call ``invalidate_catalog_caches`` first: the storefront refetches at
  once, and must not get (and keep for minutes) the pre-edit copy.
* The version is read on every request, not cached per process, so a bump is
  seen by every API task at once.
* Redis unavailable → requests pass straight through (logged once per minute).

Entries are stored gzip-compressed (a one-line JSON header + the gzip body) and sent as-is
to clients that accept gzip: menu/landing/search-options are 95-343 KB of JSON, so this cuts
transfer ~85% and the per-hit CPU of serving them.

Responses carry ``X-Cache: HIT | STALE | MISS`` for load tests and debugging.
"""

from __future__ import annotations

import gzip
import json
import logging
import re
import time
from typing import Any

from app.core.config import Settings
from app.core.rate_limiting import UnavailableRedisClient

logger = logging.getLogger(__name__)

API = "/api/v1"
# Exact route shapes only. A new route is NOT cached until it's reviewed and added here,
# so anything personalised (search results, /me, cohorts with live seat counts) stays out.
CACHEABLE_ROUTES = [
    # Public B2B library/showcase reads (no personal data; admin edits live under /admin/ and invalidate).
    re.compile(rf"^{API}/b2b/(overview|courses|trainers|categories|tracks|services|companies|stories|stats)$"),
    re.compile(rf"^{API}/b2b/courses/b2b-\d+$"),
]
INVALIDATE_PREFIX = f"{API}/admin/"
VERSION_KEY = "b2b:pubcache:version"
MAX_BODY_BYTES = 2 * 1024 * 1024


def _bytes_redis(url: str) -> Any:
    try:
        from redis.asyncio import Redis
    except ImportError:
        return UnavailableRedisClient()
    return Redis.from_url(url)


_shared_redis: Any | None = None


def _shared_client() -> Any:
    global _shared_redis
    if _shared_redis is None:
        from app.core.config import get_settings

        _shared_redis = _bytes_redis(get_settings().redis_url)
    return _shared_redis


async def catalog_cache_version(redis: Any | None = None) -> str:
    """Current catalog cache generation. Shared-cache keys built from it (public responses,
    lexical search) stop matching the moment an admin write bumps it."""
    raw = await (redis or _shared_client()).get(VERSION_KEY)
    return raw.decode() if isinstance(raw, bytes) else str(raw or "0")


async def invalidate_catalog_caches(redis: Any | None = None) -> None:
    """Drops every shared catalog read cache: public responses, lexical search results and the
    precomputed search text. Best effort: a Redis outage never fails the write that called it."""
    try:
        await (redis or _shared_client()).incr(VERSION_KEY)
    except Exception:
        logger.warning("catalog_cache_invalidate_failed", exc_info=True)
    from app.modules.search.infrastructure.search_documents import mark_stale

    await mark_stale()


def encode_entry(content_type: str, body: bytes, fresh_until: float) -> bytes:
    header = json.dumps({"content_type": content_type, "fresh_until": fresh_until}, separators=(",", ":"))
    return header.encode("utf-8") + b"\n" + gzip.compress(body, compresslevel=6)


def decode_entry(raw: bytes) -> tuple[dict, bytes]:
    header, _, compressed = raw.partition(b"\n")
    return json.loads(header), compressed


def accepts_gzip(scope) -> bool:  # type: ignore[no-untyped-def]
    for name, value in scope.get("headers", []):
        if name == b"accept-encoding":
            return b"gzip" in value.lower()
    return False


def is_cacheable(path: str) -> bool:
    return any(pattern.match(path) for pattern in CACHEABLE_ROUTES)


def cache_key(version: str, path: str, query_string: bytes) -> str:
    query = "&".join(sorted(part for part in query_string.decode("latin-1").split("&") if part))
    # v2 = gzip entry format; old-format entries (v1, plain key) are simply never read again.
    return f"b2b:pubcache:v2:{version}:{path}?{query}"


class PublicResponseCacheMiddleware:
    def __init__(self, app, *, settings: Settings, redis: Any | None = None) -> None:  # type: ignore[no-untyped-def]
        self.app = app
        # Read per request (not once here) so tests and runtime toggles take effect.
        self._settings = settings
        self._ttl = settings.public_cache_ttl_seconds
        self._stale = settings.public_cache_stale_seconds
        self._redis = redis if redis is not None else _bytes_redis(settings.redis_url)
        self._last_error_log = 0.0

    async def __call__(self, scope, receive, send):  # type: ignore[no-untyped-def]
        if scope["type"] != "http" or not self._settings.public_cache_enabled:
            await self.app(scope, receive, send)
            return
        method, path = scope["method"], scope["path"]
        if method != "GET":
            if path.startswith(INVALIDATE_PREFIX):
                await self._passthrough_and_invalidate(scope, receive, send)
            else:
                await self.app(scope, receive, send)
            return
        if not is_cacheable(path):
            await self.app(scope, receive, send)
            return

        try:
            key = cache_key(await self._current_version(), path, scope.get("query_string", b""))
            raw = await self._redis.get(key)
        except Exception:
            self._log_unavailable()
            await self.app(scope, receive, send)
            return

        if raw:
            entry, compressed = decode_entry(raw)
            if entry["fresh_until"] > time.time():
                await self._send_cached(scope, send, entry, compressed, "HIT")
                return
            # Stale: one request refreshes, everyone else gets the stale copy.
            try:
                won = await self._redis.set(f"{key}:lock", "1", nx=True, ex=30)
            except Exception:
                won = True
            if not won:
                await self._send_cached(scope, send, entry, compressed, "STALE")
                return

        await self._fetch_and_store(scope, receive, send, key)

    async def _fetch_and_store(self, scope, receive, send, key: str) -> None:  # type: ignore[no-untyped-def]
        start: dict[str, Any] = {}
        chunks: list[bytes] = []
        size = 0
        too_big = False

        async def capture(message):  # type: ignore[no-untyped-def]
            nonlocal size, too_big
            if message["type"] == "http.response.start":
                start.update(message)
                message = {**message, "headers": [*message.get("headers", []), (b"x-cache", b"MISS")]}
            elif message["type"] == "http.response.body" and not too_big:
                body = message.get("body", b"")
                size += len(body)
                if size > MAX_BODY_BYTES:
                    too_big = True
                    chunks.clear()
                else:
                    chunks.append(body)
            await send(message)

        await self.app(scope, receive, capture)

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in start.get("headers", [])}
        if start.get("status") != 200 or too_big or "application/json" not in headers.get("content-type", ""):
            return
        value = encode_entry(headers["content-type"], b"".join(chunks), time.time() + self._ttl)
        try:
            await self._redis.set(key, value, ex=self._ttl + self._stale)
            await self._redis.delete(f"{key}:lock")
        except Exception:
            self._log_unavailable()

    async def _passthrough_and_invalidate(self, scope, receive, send) -> None:  # type: ignore[no-untyped-def]
        status = 0

        async def watch(message):  # type: ignore[no-untyped-def]
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        await self.app(scope, receive, watch)
        if 200 <= status < 300:
            # Again after the write: anything cached while the handler ran is dropped too.
            await invalidate_catalog_caches(self._redis)

    async def _current_version(self) -> str:
        return await catalog_cache_version(self._redis)

    def _log_unavailable(self) -> None:
        now = time.monotonic()
        if now - self._last_error_log > 60:
            self._last_error_log = now
            logger.warning("public_cache_unavailable", exc_info=True)

    @staticmethod
    async def _send_cached(scope, send, entry: dict, compressed: bytes, state: str) -> None:  # type: ignore[no-untyped-def]
        headers = [
            (b"content-type", entry["content_type"].encode("latin-1")),
            (b"x-cache", state.encode("latin-1")),
            (b"vary", b"Accept-Encoding"),
        ]
        if accepts_gzip(scope):
            body = compressed
            headers.append((b"content-encoding", b"gzip"))
        else:
            body = gzip.decompress(compressed)
        headers.append((b"content-length", str(len(body)).encode("latin-1")))
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": body})
