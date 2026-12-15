"""
Planned TSS per hour for strength and mobility, from the athlete's own history.

Actual TSS is heart-rate only, and a lifting or mobility session sits mostly below zone 1, so
a fixed intensity overstates or understates it depending on how the athlete trains. No
published planned-TSS value for strength fits an HR-based TSS: practitioner numbers such as
Friel's RPE x 10 per hour or 50-70 TSS/h include muscular load that HR TSS doesn't count. So a
planned session is priced at the median TSS per hour of the athlete's recent sessions of that
sport, and at DEFAULT_GYM_TSS_PER_HOUR when there are too few of them.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Any

logger = logging.getLogger(__name__)

GYM_SPORTS = ("strength", "mobility")

# ~14 TSS per hour (an IF of about 0.374): a typical HR-only score for an hour of lifting.
DEFAULT_GYM_TSS_PER_HOUR = 14.0

HISTORY_DAYS = 180
MIN_SESSIONS = 3
MIN_SESSION_SECONDS = 10 * 60
CACHE_SECONDS = 600

_cache: dict[tuple[str, str], tuple[float, float]] = {}
_lock = threading.Lock()


def is_gym_sport(sport: Any) -> bool:
    return str(sport or "").strip().lower() in GYM_SPORTS


def median_tss_per_hour(rows: list[dict[str, Any]]) -> float | None:
    """Median TSS per hour of the sessions that count (tss > 0, at least 10 min), or None
    when fewer than MIN_SESSIONS do."""
    rates: list[float] = []
    for r in rows:
        try:
            tss = float(r.get("tss") or 0)
            secs = float(r.get("duration_seconds") or 0)
        except (TypeError, ValueError):  # expected: malformed row, skip it
            continue
        if tss > 0 and secs >= MIN_SESSION_SECONDS:
            rates.append(tss / (secs / 3600.0))
    if len(rates) < MIN_SESSIONS:
        return None
    return round(float(median(rates)), 1)


def _fetch_rates(db: Any, athlete_id: str) -> dict[str, float]:
    """Both gym sports' rates in one query."""
    since = (datetime.now(timezone.utc) - timedelta(days=HISTORY_DAYS)).isoformat()
    res = (
        db.table("workouts")
        .select("sport,tss,duration_seconds,started_at")
        .eq("athlete_id", athlete_id)
        .in_("sport", list(GYM_SPORTS))
        .gte("started_at", since)
        .gt("tss", 0)
        .gte("duration_seconds", MIN_SESSION_SECONDS)
        .execute()
    )
    rows = res.data or []
    out: dict[str, float] = {}
    for sport in GYM_SPORTS:
        rate = median_tss_per_hour([r for r in rows if isinstance(r, dict) and r.get("sport") == sport])
        out[sport] = rate if rate is not None else DEFAULT_GYM_TSS_PER_HOUR
    return out


def gym_rates(db: Any, athlete_id: str) -> dict[str, float]:
    """{"strength": TSS/h, "mobility": TSS/h} for the athlete, cached in-process for 10 min.
    Falls back to DEFAULT_GYM_TSS_PER_HOUR (and doesn't cache) when the query fails."""
    aid = str(athlete_id or "")
    now = time.monotonic()
    with _lock:
        hits = {s: _cache.get((aid, s)) for s in GYM_SPORTS}
    if aid and all(h and now - h[1] < CACHE_SECONDS for h in hits.values()):
        return {s: hits[s][0] for s in GYM_SPORTS}  # type: ignore[index]
    if not aid or db is None:
        return {s: DEFAULT_GYM_TSS_PER_HOUR for s in GYM_SPORTS}
    try:
        rates = _fetch_rates(db, aid)
    except Exception:  # never fail a plan read over this
        logger.warning("[planned_tss_rates] history query failed, using default rates", exc_info=True)
        return {s: DEFAULT_GYM_TSS_PER_HOUR for s in GYM_SPORTS}
    with _lock:
        for s, v in rates.items():
            _cache[(aid, s)] = (v, now)
    return rates


def gym_tss_per_hour(db: Any, athlete_id: str, sport: Any) -> float:
    """The athlete's planned TSS per hour for a strength / mobility session."""
    s = str(sport or "").strip().lower()
    if s not in GYM_SPORTS:
        return DEFAULT_GYM_TSS_PER_HOUR
    return gym_rates(db, athlete_id)[s]


def gym_rate_for(db: Any, athlete_id: str, sport: Any) -> float | None:
    """The rate to pass to planned_tss / consistent_plan_fields: only looked up for
    strength / mobility (None, unused, for every other sport)."""
    return gym_tss_per_hour(db, athlete_id, sport) if is_gym_sport(sport) else None


def clear_cache() -> None:
    with _lock:
        _cache.clear()
