"""
Async Redis client singleton.

Returns None (and logs a warning) when REDIS_URL is not configured, so all
callers can degrade gracefully rather than crashing.

REDIS_URL may carry a password (redis://:<password>@host:6379 or
redis://default:<password>@host:6379); in production it comes from the astraphe-env
Secret. See redis_client_kwargs() for why a password without a username is sent as
the "default" user.
"""

import logging
import threading
from urllib.parse import urlsplit, urlunsplit
from typing import Optional

logger = logging.getLogger(__name__)

_client = None


def redis_url_has_password(url: str | None) -> bool:
    if not url:
        return False
    try:
        return bool(urlsplit(url).password)
    except ValueError:  # expected: malformed URL
        return False


def describe_redis_url(url: str | None) -> str:
    """The URL without credentials, safe to log."""
    if not url:
        return "unset"
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    port = f":{parsed.port}" if parsed.port else ""
    netloc = f"{host}{port}" if host else parsed.netloc.split("@")[-1]
    return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))


def redis_client_kwargs(url: str | None) -> dict:
    """
    Extra from_url() kwargs for REDIS_URL. A URL with a password but no username
    authenticates as the "default" user (AUTH default <password>) rather than the legacy
    AUTH <password>. On Redis 6+ the two-argument form succeeds even while the server
    still has no password (nopass accepts any password), whereas AUTH <password> is an
    error there. That lets the password go into REDIS_URL *before* Redis starts
    requiring it, so the rollout has no window where the app can't connect. On a Redis
    older than 6, redis-py retries with AUTH <password> by itself.
    """
    if not url:
        return {}
    try:
        parsed = urlsplit(url)
        has_password = parsed.password is not None and parsed.password != ""
        has_username = bool(parsed.username)
    except ValueError:  # expected: malformed URL; let from_url report it
        return {}
    if has_password and not has_username:
        return {"username": "default"}
    return {}


def get_redis():
    """
    Returns the redis.asyncio.Redis client, or None if REDIS_URL is not set.
    The client is created lazily; no network connection is made until the
    first command is issued.
    """
    global _client
    if _client is None:
        from app.config import settings

        if not settings.REDIS_URL:
            return None
        try:
            from redis.asyncio import Redis

            _client = Redis.from_url(
                settings.REDIS_URL,
                decode_responses=True,
                socket_connect_timeout=2,
                socket_timeout=2,
                **redis_client_kwargs(settings.REDIS_URL),
            )
            logger.info("Redis client initialised (%s)", describe_redis_url(settings.REDIS_URL))
        except Exception as exc:
            logger.warning("Redis client init failed: %s", exc)
    return _client


_sync_client = None
_sync_client_lock = threading.Lock()


def get_sync_redis():
    """
    Blocking redis.Redis client for code that runs in worker threads (sync services:
    Garmin login, Gemini quota, coach context). None without REDIS_URL. Same short
    timeouts as the async client, so a slow Redis can't stall a request for long;
    callers treat any error as "Redis unavailable" and fall back to process memory.
    """
    global _sync_client
    if _sync_client is not None:
        return _sync_client
    from app.config import settings

    if not settings.REDIS_URL:
        return None
    # Double-checked: worker threads can reach a cold start together; build one client.
    with _sync_client_lock:
        if _sync_client is not None:
            return _sync_client
        try:
            from redis import Redis

            _sync_client = Redis.from_url(
                settings.REDIS_URL,
                decode_responses=True,
                socket_connect_timeout=2,
                socket_timeout=2,
                **redis_client_kwargs(settings.REDIS_URL),
            )
        except Exception as exc:
            logger.warning("Sync Redis client init failed: %s", exc)
    return _sync_client


async def close_redis() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


async def ping_redis() -> bool:
    """Health-check helper. Returns True if Redis is reachable."""
    r = get_redis()
    if r is None:
        return False
    try:
        return await r.ping()
    except Exception as exc:
        from app.config import settings

        logger.warning(
            "Redis ping failed for %s: %s",
            describe_redis_url(settings.REDIS_URL),
            exc,
        )
        return False
