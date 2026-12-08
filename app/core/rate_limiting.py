from dataclasses import dataclass
from typing import Protocol


class RedisLike(Protocol):
    async def incr(self, name: str) -> int:
        ...

    async def expire(self, name: str, time: int) -> object:
        ...


class UnavailableRedisClient:
    async def incr(self, name: str) -> int:
        raise RuntimeError("redis package is not installed")

    async def expire(self, name: str, time: int) -> object:
        raise RuntimeError("redis package is not installed")


@dataclass(frozen=True)
class RateLimitPolicy:
    name: str
    per_minute: int
    per_hour: int


@dataclass(frozen=True)
class RateLimitResult:
    allowed: bool
    retry_after: int | None = None
    key: str | None = None


class RedisRateLimiter:
    def __init__(self, redis: RedisLike) -> None:
        self._redis = redis

    async def check(
        self,
        *,
        policy: RateLimitPolicy,
        identifiers: list[str],
    ) -> RateLimitResult:
        for identifier in identifiers:
            minute = await self._increment(f"rate:{policy.name}:m:{identifier}", 60)
            if minute > policy.per_minute:
                return RateLimitResult(False, retry_after=60, key=identifier)
            hour = await self._increment(f"rate:{policy.name}:h:{identifier}", 3600)
            if hour > policy.per_hour:
                return RateLimitResult(False, retry_after=3600, key=identifier)
        return RateLimitResult(True)

    async def _increment(self, key: str, ttl_seconds: int) -> int:
        value = await self._redis.incr(key)
        if value == 1:
            await self._redis.expire(key, ttl_seconds)
        return int(value)


def create_redis_client(redis_url: str) -> RedisLike:
    try:
        from redis.asyncio import Redis
    except ImportError:
        return UnavailableRedisClient()
    return Redis.from_url(redis_url, encoding="utf-8", decode_responses=True)
