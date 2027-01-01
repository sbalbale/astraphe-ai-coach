"""
Sliding-window rate limiter.

When REDIS_URL is configured:
  Uses Redis sorted sets + an atomic Lua script. Correct across multiple
  backend instances (Cloud Run scale-out, multiple workers).

When Redis is unavailable or not configured:
  Falls back to an in-process dict. Suitable for single-instance deployments
  and local development. State is lost on restart.
"""

import asyncio
import logging
import os
from time import time

from fastapi import HTTPException

logger = logging.getLogger(__name__)

# Atomic Lua sliding window.
# - Removes entries older than `window` seconds.
# - If count + cost <= limit, adds `cost` entries and returns 1 (allowed).
# - Otherwise returns 0 (denied) without adding.
_LUA = """
local key    = KEYS[1]
local now    = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local limit  = tonumber(ARGV[3])
local member = ARGV[4]
local cost   = tonumber(ARGV[5] or '1')
redis.call('zremrangebyscore', key, '-inf', now - window)
local count = redis.call('zcard', key)
if count + cost <= limit then
    if cost == 1 then
        redis.call('zadd', key, now, member)
    else
        for i = 1, cost do
            redis.call('zadd', key, now, member .. ':' .. i)
        end
    end
    redis.call('expire', key, window + 1)
    return 1
end
return 0
"""


class RateLimiter:
    """
    Drop-in replacement for the previous in-memory RateLimiter.
    Uses Redis when available; falls back to in-process state otherwise.
    """

    # The in-memory fallback keys on caller IPs and user ids, so without pruning it grows
    # with every distinct caller for as long as Redis is down. Empty windows are swept
    # every _SWEEP_EVERY checks. Past _MAX_KEYS it sweeps first, and only if that isn't
    # enough drops the least recently touched keys, down to 90% of the cap (dicts keep insertion order and each
    # check re-inserts its key). A dropped key starts a fresh window: the price of a
    # bounded fallback, and only reachable with 50k live callers at once.
    _MAX_KEYS = 50_000
    _SWEEP_EVERY = 1_000

    def __init__(self) -> None:
        self._memory: dict[str, list[float]] = {}
        self._windows: dict[str, int] = {}
        self._checks = 0
        self._lock = asyncio.Lock()

    async def check(self, key: str, limit: int, window_seconds: int, cost: int = 1) -> bool:
        """Count ``cost`` hits (e.g. kilobytes for a byte budget) against ``limit`` per
        window; all or nothing. A cost over the limit is never allowed."""
        from app.core.redis import get_redis

        cost = max(1, int(cost))
        redis = get_redis()
        if redis is not None:
            try:
                return await self._redis_check(redis, key, limit, window_seconds, cost)
            except Exception as exc:
                logger.warning("Redis rate-limit check failed, using memory: %s", exc)
        return await self._memory_check(key, limit, window_seconds, cost)

    async def require(self, key: str, limit: int, window_seconds: int, detail: str) -> None:
        if not await self.check(key, limit, window_seconds):
            raise HTTPException(status_code=429, detail=detail)

    async def refund(self, key: str) -> None:
        """Give back the newest hit on ``key`` (an action that was counted but then failed,
        e.g. a data export that couldn't be built). Best effort; never raises."""
        from app.core.redis import get_redis

        redis = get_redis()
        if redis is not None:
            try:
                await redis.zpopmax(f"rl:{key}", 1)
                return
            except Exception as exc:  # noqa: BLE001
                logger.warning("Redis rate-limit refund failed, using memory: %s", exc)
        async with self._lock:
            hits = self._memory.get(key)
            if hits:
                hits.pop()

    async def _redis_check(self, redis, key: str, limit: int, window_seconds: int, cost: int = 1) -> bool:
        now = time()
        member = f"{now:.6f}:{os.urandom(3).hex()}"
        result = await redis.eval(
            _LUA,
            1,
            f"rl:{key}",
            now,
            window_seconds,
            limit,
            member,
            cost,
        )
        return bool(result)

    async def _memory_check(self, key: str, limit: int, window_seconds: int, cost: int = 1) -> bool:
        async with self._lock:
            now = time()
            cutoff = now - window_seconds
            hits = [t for t in self._memory.pop(key, ()) if t > cutoff]
            self._windows[key] = window_seconds
            allowed = len(hits) + cost <= limit
            if allowed:
                hits.extend([now] * cost)
            if hits:
                self._memory[key] = hits  # re-inserted: now the most recently touched
            else:
                self._windows.pop(key, None)
            self._checks += 1
            if self._checks % self._SWEEP_EVERY == 0:
                self._sweep(now)
            if len(self._memory) > self._MAX_KEYS:
                # Full: sweep, then evict down to 90% so the next new callers don't each
                # pay for a full scan.
                self._sweep(now)
                target = self._MAX_KEYS * 9 // 10
                while len(self._memory) > target:
                    oldest = next(iter(self._memory))
                    del self._memory[oldest]
                    self._windows.pop(oldest, None)
            return allowed

    def _sweep(self, now: float) -> None:
        """Drop keys whose every hit has left its window."""
        for k in [k for k, hits in self._memory.items() if not hits or hits[-1] <= now - self._windows.get(k, 0)]:
            del self._memory[k]
            self._windows.pop(k, None)
