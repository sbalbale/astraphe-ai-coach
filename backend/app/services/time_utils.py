from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any


logger = logging.getLogger(__name__)

MIN_TIMEZONE_OFFSET_MIN = -14 * 60
MAX_TIMEZONE_OFFSET_MIN = 14 * 60


def coerce_timezone_offset_min(value: Any) -> int:
    """Return a sane fixed UTC offset in minutes."""
    try:
        offset = int(value)
    except (TypeError, ValueError):  # expected: missing/bad offset means UTC
        return 0
    return max(MIN_TIMEZONE_OFFSET_MIN, min(MAX_TIMEZONE_OFFSET_MIN, offset))


def local_datetime_from_timezone_offset(
    offset_min: Any,
    now_utc: datetime | None = None,
) -> datetime:
    """
    Convert a UTC instant to the athlete's fixed-offset local datetime.

    `timezone_offset_min` follows the app convention: local time = UTC + offset.
    Example: US Eastern daylight time is -240.
    """
    offset = coerce_timezone_offset_min(offset_min)
    tz = timezone(timedelta(minutes=offset))
    utc_now = now_utc or datetime.now(timezone.utc)
    if utc_now.tzinfo is None:
        utc_now = utc_now.replace(tzinfo=timezone.utc)
    return utc_now.astimezone(tz)


def local_date_from_timezone_offset(
    offset_min: Any,
    now_utc: datetime | None = None,
) -> date:
    return local_datetime_from_timezone_offset(offset_min, now_utc).date()


# athletes.timezone_offset_min was read on almost every request (athlete_local_date).
# It changes only when the app reports a new offset (profile PATCH), which drops it
# through invalidate_athlete_caches(profile=True).
#
# With Redis configured, Redis is the only copy, so a change on one replica reaches the
# other: tz_offset:{athlete} -> {offset, version}, and tz_offset_ver:{athlete} is bumped
# (INCR) by every invalidation. The version is read before the DB lookup, so a lookup
# that was in flight during an invalidation stores under the old version and is never
# served. A Redis error falls through to the DB. Without Redis, this process keeps the
# offsets, with a per-athlete generation counter in place of the version. The lookup is
# sync (worker threads and sync services), so it uses the blocking Redis client.
_TZ_CACHE_MAX = 10_000
_TZ_VERSION_TTL_SEC = 86400
_tz_cache: dict[str, tuple[int, float]] = {}
# Bumped by invalidation; a read that started before the bump doesn't store its result.
_tz_generation: dict[str, tuple[int, float]] = {}  # athlete -> (generation, monotonic time bumped)
_TZ_GEN_KEEP_SEC = 3600  # an in-flight lookup never outlives this
_tz_lock = threading.Lock()


def _tz_cache_ttl() -> int:
    try:
        from app.config import settings

        return max(0, int(settings.TIMEZONE_CACHE_TTL_SEC))
    except Exception:  # noqa: BLE001 - expected: missing/bad setting disables the cache
        return 0


def _tz_key(athlete_id: str) -> str:
    return f"tz_offset:{athlete_id}"


def _tz_version_key(athlete_id: str) -> str:
    return f"tz_offset_ver:{athlete_id}"


def _bump_local_tz_generation(athlete_id: str) -> None:
    with _tz_lock:
        _tz_cache.pop(athlete_id, None)
        _tz_generation[athlete_id] = (_tz_generation.get(athlete_id, (0, 0.0))[0] + 1, time.monotonic())
        if len(_tz_generation) > _TZ_CACHE_MAX:
            cutoff = time.monotonic() - _TZ_GEN_KEEP_SEC
            for key in [k for k, v in _tz_generation.items() if v[1] < cutoff]:
                _tz_generation.pop(key, None)


async def invalidate_timezone_offset(athlete_id: str) -> None:
    """Drop an athlete's cached offset on every replica. Never raises."""
    _bump_local_tz_generation(athlete_id)
    from app.core import redis as redis_mod

    r = redis_mod.get_redis()
    if r is None:
        return
    try:
        async with r.pipeline(transaction=True) as pipe:
            pipe.incr(_tz_version_key(athlete_id))
            pipe.expire(_tz_version_key(athlete_id), _TZ_VERSION_TTL_SEC)
            pipe.delete(_tz_key(athlete_id))
            await pipe.execute()
    except Exception:  # noqa: BLE001 - expires on its TTL instead
        logger.warning("timezone cache invalidation failed for athlete_id=%s", athlete_id, exc_info=True)


def clear_timezone_offset_cache() -> None:
    """This process's copy only (tests)."""
    with _tz_lock:
        _tz_cache.clear()
        _tz_generation.clear()


def _store_timezone_offset(athlete_id: str, offset: int, generation: int, ttl: int) -> None:
    now = time.monotonic()
    with _tz_lock:
        if _tz_generation.get(athlete_id, (0, 0.0))[0] != generation:
            return
        if len(_tz_cache) >= _TZ_CACHE_MAX:
            for key in [k for k, v in _tz_cache.items() if v[1] <= now]:
                _tz_cache.pop(key, None)
            if len(_tz_cache) >= _TZ_CACHE_MAX:
                _tz_cache.clear()
        _tz_cache[athlete_id] = (offset, now + ttl)


def _redis_tz_lookup(r: Any, athlete_id: str) -> tuple[int | None, str | None]:
    """(cached offset or None, version to store under; None = don't store)."""
    try:
        pipe = r.pipeline(transaction=False)
        pipe.get(_tz_version_key(athlete_id))
        pipe.get(_tz_key(athlete_id))
        ver, raw = pipe.execute()
    except Exception:  # noqa: BLE001 - Redis down: read the DB (a process copy would miss other replicas' invalidations)
        logger.debug("timezone cache: redis read failed", exc_info=True)
        return None, None
    version = str(ver or "0")
    if not raw:
        return None, version
    try:
        data = json.loads(raw)
        if str(data["version"]) == version:
            return coerce_timezone_offset_min(data["offset"]), version
    except (ValueError, TypeError, KeyError):  # expected: malformed entry reads as a miss
        pass
    return None, version


def fetch_athlete_timezone_offset_min(db: Any, athlete_id: str) -> int:
    ttl = _tz_cache_ttl()
    r = None
    version: Any = None
    if ttl > 0:
        from app.core import redis as redis_mod

        r = redis_mod.get_sync_redis()
        if r is not None:
            cached, version = _redis_tz_lookup(r, athlete_id)
            if cached is not None:
                return cached
        else:
            hit = _tz_cache.get(athlete_id)
            if hit is not None and hit[1] > time.monotonic():
                return hit[0]
            version = _tz_generation.get(athlete_id, (0, 0.0))[0]
    try:
        res = (
            db.table("athletes")
            .select("timezone_offset_min")
            .eq("id", athlete_id)
            .maybe_single()
            .execute()
        )
        row = res.data if res else None
        offset = coerce_timezone_offset_min((row or {}).get("timezone_offset_min"))
    except Exception:
        logger.warning("timezone offset lookup failed for athlete_id=%s; using UTC", athlete_id, exc_info=True)
        return 0
    if row and ttl > 0 and version is not None:  # a missing row (not onboarded yet) isn't cached
        if r is None:
            _store_timezone_offset(athlete_id, offset, version, ttl)
        else:
            try:
                r.set(_tz_key(athlete_id), json.dumps({"offset": offset, "version": version}), ex=ttl)
            except Exception:  # noqa: BLE001 - the cache is best effort
                logger.debug("timezone cache: redis write failed", exc_info=True)
    return offset


def athlete_local_datetime(db: Any, athlete_id: str) -> datetime:
    offset = fetch_athlete_timezone_offset_min(db, athlete_id)
    return local_datetime_from_timezone_offset(offset)


def athlete_local_date(db: Any, athlete_id: str) -> date:
    return athlete_local_datetime(db, athlete_id).date()


def format_duration_min(minutes: Any, style: str = "workout") -> str | None:
    """A duration the way the coach should say it (the model repeated raw values such as
    "449 minutes" or "322 minutes").

    workout (sessions, blocks, moving time):
      - short reps, i.e. anything under 10 minutes or with seconds: "M:SS min"
        (0.5 -> "0:30 min", 1 -> "1:00 min", 2.25 -> "2:15 min", 5 -> "5:00 min")
      - up to 90 minutes: "45 min", "90 min"
      - over 90: hours and minutes, "1h 31m", "3h 10m", whole hours "2h"
    sleep (sleep, time in bed, naps): always "Xh Ym" ("0h 45m", "7h 29m", "8h 0m")."""
    try:
        total = float(minutes)
    except (TypeError, ValueError):  # expected: non-numeric duration has no label
        return None
    if total != total or total < 0:  # NaN / negative
        return None
    secs = int(round(total * 60))
    if style == "sleep":
        h, m = divmod(int(round(secs / 60)), 60)
        return f"{h}h {m}m"
    if secs > 90 * 60:
        h, rest = divmod(int(round(secs / 60)), 60)
        return f"{h}h {rest}m" if rest else f"{h}h"
    m, s = divmod(secs, 60)
    if s or m < 10:
        return f"{m}:{s:02d} min"
    return f"{m} min"


_SLEEP_HINTS = ("sleep", "bed", "nap")
_DURATION_KEY = re.compile(r"^(?P<base>.*?(?:duration|time|minutes|sleep|bed|nap)[a-z0-9_]*?)_(?P<unit>min|mins|minutes|s|sec|secs|seconds)$")
_SKIP_KEYS = re.compile(r"(^|_)(per|pace|hr|rate|offset|tz|timezone|timestamp)(_|$)")


def with_duration_text(value: Any) -> Any:
    """Tool results for the coach with a ready-to-say text next to every duration
    (duration_min: 90 -> duration_text: "90 min"; sleep_duration_min: 449 ->
    sleep_duration_text: "7h 29m"), so it never has to turn raw minutes into words."""
    if isinstance(value, list):
        return [with_duration_text(v) for v in value]
    if not isinstance(value, dict):
        return value
    out: dict[str, Any] = {}
    for key, v in value.items():
        out[key] = with_duration_text(v)
        if not isinstance(key, str) or isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        k = key.lower()
        if k == "duration_minutes":  # plan blocks / sessions
            m = _DURATION_KEY.match("duration_min")
        else:
            m = _DURATION_KEY.match(k)
        if not m or _SKIP_KEYS.search(m.group("base")):
            continue
        minutes = float(v) / 60.0 if m.group("unit") in ("s", "sec", "secs", "seconds") else float(v)
        style = "sleep" if any(h in k for h in _SLEEP_HINTS) else "workout"
        text_key = f"{m.group('base')}_text"
        if text_key not in value and text_key not in out and (text := format_duration_min(minutes, style)):
            out[text_key] = text
    return out
