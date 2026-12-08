"""Process-wide Redis client for cross-process notifications.

The settings runtime publishes a "changed" event after every admin write, and each
API/worker process listens for it to refresh its in-memory overlay. Redis is an
optimization: every failure is swallowed (the TTL refresh still converges).
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any

import redis.asyncio as redis

_clients: list[redis.Redis] = []


@lru_cache(maxsize=4)
def redis_client(redis_url: str) -> redis.Redis:
    client = redis.Redis.from_url(redis_url, encoding="utf-8", decode_responses=True)
    _clients.append(client)
    return client


def reset_redis_clients() -> None:
    """Drop cached clients (tests and settings refreshes that changed REDIS_URL)."""
    redis_client.cache_clear()
    _clients.clear()


async def close_redis_clients() -> None:
    for client in list(_clients):
        try:
            await client.aclose()
        except Exception:  # noqa: BLE001 - shutdown must not raise
            pass
    reset_redis_clients()


async def publish_event(redis_url: str, channel: str, message: str) -> bool:
    """Best-effort publish. Returns False when Redis is unreachable."""
    try:
        client: Any = redis_client(redis_url)
        await client.publish(channel, message)
        return True
    except Exception:  # noqa: BLE001 - notifications must never break a write
        return False
