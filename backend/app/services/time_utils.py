from __future__ import annotations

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
# It changes only when the app reports a new offset (profile PATCH), which drops the
# entry through invalidate_athlete_caches(profile=True); other replicas catch up within
# the TTL. Plain dict operations, so sync callers in worker threads can share it.
_TZ_CACHE_MAX = 10_000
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


def invalidate_timezone_offset(athlete_id: str) -> None:
    with _tz_lock:
        _tz_cache.pop(athlete_id, None)
        _tz_generation[athlete_id] = (_tz_generation.get(athlete_id, (0, 0.0))[0] + 1, time.monotonic())
        if len(_tz_generation) > _TZ_CACHE_MAX:
            cutoff = time.monotonic() - _TZ_GEN_KEEP_SEC
            for key in [k for k, v in _tz_generation.items() if v[1] < cutoff]:
                _tz_generation.pop(key, None)


def clear_timezone_offset_cache() -> None:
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


def fetch_athlete_timezone_offset_min(db: Any, athlete_id: str) -> int:
    ttl = _tz_cache_ttl()
    hit = _tz_cache.get(athlete_id) if ttl > 0 else None
    if hit is not None and hit[1] > time.monotonic():
        return hit[0]
    generation = _tz_generation.get(athlete_id, (0, 0.0))[0]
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
        if row and ttl > 0:  # a missing row (not onboarded yet) isn't cached
            _store_timezone_offset(athlete_id, offset, generation, ttl)
        return offset
    except Exception:
        logger.warning("timezone offset lookup failed for athlete_id=%s; using UTC", athlete_id, exc_info=True)
        return 0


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
