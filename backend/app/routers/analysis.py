from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta, timezone
import re
from typing import Any, Dict, Optional
from uuid import UUID

import numpy as np
from fastapi import APIRouter, Depends, HTTPException, Query
from supabase import Client

from app.core.aio import gather_or_cancel
from app.core.executors import run_llm_blocking
from app.services.background import spawn as spawn_background
from app.core.rate_limiter import RateLimiter
from app.services.tiers import has_premium_access

from app.dependencies import (
    get_current_athlete,
    get_current_gemini_analysis_model,
    get_current_user_tier,
    get_user_db,
    require_ai_consents,
    run_supabase_call,
)
from app.services.algorithms import compute_z_score
from app.services.analysis_cache import (
    analysis_cache_is_valid,
    fingerprint_context,
    format_analysis_failure_model,
    generate_gemini_analysis,
    get_cached_analysis,
    is_retryable_failed_analysis,
    upsert_analysis,
)


router = APIRouter(prefix="/v1/analysis", tags=["Analysis"])
logger = logging.getLogger(__name__)

_regen_in_flight: set[str] = set()
# Held in Redis too, so the two API replicas don't both run the same LLM generation
# (the set alone only covered one process). The TTL frees a lock whose holder died.
_REGEN_LOCK_TTL_SEC = 120
_regen_tokens: dict[str, str] = {}
_RELEASE_LUA = "if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end return 0"


async def _claim_regen(flight_key: str) -> bool:
    """True when this request may run the regeneration (no one else is)."""
    if flight_key in _regen_in_flight:
        return False
    from app.core.redis import get_redis

    r = get_redis()
    if r is not None:
        import secrets

        token = secrets.token_hex(8)
        try:
            if not await r.set(f"regen:{flight_key}", token, nx=True, ex=_REGEN_LOCK_TTL_SEC):
                return False  # the other replica is generating it
            _regen_tokens[flight_key] = token
        except Exception as exc:  # Redis down: this process's guard only
            logger.warning("regen lock via Redis failed, process-local only: %s", exc)
    _regen_in_flight.add(flight_key)
    return True


async def _release_regen(flight_key: str) -> None:
    _regen_in_flight.discard(flight_key)
    token = _regen_tokens.pop(flight_key, None)
    if token is None:
        return
    from app.core.redis import get_redis

    r = get_redis()
    if r is None:
        return
    try:
        await r.eval(_RELEASE_LUA, 1, f"regen:{flight_key}", token)  # only our own lock
    except Exception as exc:
        logger.warning("regen lock release failed (expires on its TTL): %s", exc)
# Bumping a version regenerates that kind's cached text (it is part of the fingerprint).
_ANALYSIS_PROMPT_POLICY_VERSION: dict[str, str] = {
    "strain": "2026-12-10-plain-words-v3",
    "dashboard_summary": "2026-12-10-plain-words-v2",
    "recovery": "2026-12-10-plain-words-v1",
    "sleep": "2026-12-10-plain-words-v1",
    "training_load": "2026-12-10-plain-words-v1",
    "workout": "2026-12-10-plain-words-v1",
    "time_in_zones": "2026-12-10-plain-words-v1",
}

# Every analysis is read in the app, next to the same numbers: name them as the app does and
# round them the same way ("strain_score of 51", "TSB of 6.09" read as a data dump).
_PLAIN_WORDS_RULES = (
    "- Name metrics in plain words, as the app shows them: strain, recovery, sleep score, HRV, resting HR, "
    "fitness (CTL), fatigue (ATL), form (TSB), TSS. Never write a JSON key or anything with an underscore.\n"
    "- Round numbers as the app does: scores, heart rates, HRV and TSS as whole numbers; CTL, ATL and TSB "
    "to one decimal with a sign on TSB (e.g. form +6.1).\n"
)
_TIME_OF_DAY_GREETING_RE = re.compile(r"^\s*good\s+(morning|afternoon|evening)\b[\s,!.:-]*", re.IGNORECASE)


# Analysis days are bounded so the (user-controlled) cache key space, and with it the
# number of distinct LLM generations one account can trigger, stays small.
_MAX_DAYS_BACK = 400
_MAX_ZONES_WINDOW_DAYS = 120
_ZONE_SPORTS = frozenset({"all", "run", "bike", "swim", "row", "strength", "mobility", "triathlon", "other"})

# Per-athlete budget for *generated* analyses (cache hits are free).
ANALYSIS_LLM_PER_HOUR = 30
ANALYSIS_LLM_PER_DAY = 120
_analysis_limiter = RateLimiter()


def _parse_day(day: Optional[str], db: Any = None, athlete_id: Optional[str] = None) -> date:
    """The requested day, or the athlete's *local* today (not the server's UTC date)."""
    if not day:
        if db is not None and athlete_id:
            from app.services.time_utils import athlete_local_date

            return athlete_local_date(db, athlete_id)
        return date.today()
    try:
        d = date.fromisoformat(str(day)[:10])
    except ValueError:
        raise HTTPException(status_code=422, detail="day must be YYYY-MM-DD")
    today = date.today()
    if d > today + timedelta(days=1) or d < today - timedelta(days=_MAX_DAYS_BACK):
        raise HTTPException(status_code=422, detail="day is out of range")
    return d


async def _resolve_day_and_offset(db: Any, athlete_id: str, day: Optional[str]) -> tuple[date, Optional[int]]:
    """
    The requested (validated) day, or the athlete's local today. When the timezone had
    to be read to find "today", its offset is returned too, so the context loaders
    reuse it instead of reading the athletes row a second time.
    """
    if day:
        return _parse_day(day), None
    from app.services.time_utils import local_date_from_timezone_offset

    offset = await _athlete_timezone_offset(db, athlete_id)
    return local_date_from_timezone_offset(offset), offset


class _LlmBudget:
    """
    Charged only when an analysis is actually generated (cache miss). Called from the
    worker thread that runs _get_or_compute, so it hops back to the event loop for the
    async limiter. Fails open if the limiter itself is unavailable.
    """

    def __init__(self, athlete_id: str, loop: asyncio.AbstractEventLoop):
        self.athlete_id = athlete_id
        self.loop = loop

    def take(self) -> bool:
        async def _check() -> bool:
            hour = await _analysis_limiter.check(f"{self.athlete_id}:analysis_llm:hour", ANALYSIS_LLM_PER_HOUR, 3600)
            day = await _analysis_limiter.check(f"{self.athlete_id}:analysis_llm:day", ANALYSIS_LLM_PER_DAY, 86400)
            return hour and day

        try:
            return bool(asyncio.run_coroutine_threadsafe(_check(), self.loop).result(timeout=5))
        except Exception:
            logger.warning("[analysis] LLM budget check failed, allowing the call", exc_info=True)
            return True


def _budget(athlete_id: str) -> _LlmBudget:
    return _LlmBudget(athlete_id, asyncio.get_running_loop())


def _baseline_30d(rows: list[dict], field: str) -> Optional[float]:
    vals: list[float] = []
    for r in rows:
        v = r.get(field)
        try:
            if v is None:
                continue
            fv = float(v)
            if fv == 0:
                continue
            vals.append(fv)
        except Exception:  # expected: non-numeric value, skip it
            continue
    if not vals:
        return None
    return sum(vals) / len(vals)


def _zscore_for(rows: list[dict], field: str, latest: Optional[float], span: int = 7) -> tuple[Optional[float], Optional[float], Optional[float]]:
    """Compute (z, baseline, sd) over `rows` history for `latest`. Returns Nones if no history."""
    if latest is None or not rows:
        return None, None, None
    vals: list[float] = []
    for r in rows:
        v = r.get(field)
        try:
            if v is None:
                continue
            fv = float(v)
            if fv == 0:
                continue
            vals.append(fv)
        except Exception:  # expected: non-numeric value, skip it
            continue
    if not vals:
        return None, None, None
    arr = np.array(vals, dtype=float)
    z, mean, sd = compute_z_score(float(latest), arr, span=span)
    return float(z), float(mean), float(sd)


_STALE_AFTER_HOURS = 36
_BIOMETRICS_CONTEXT_SELECT = (
    "date,hrv_rmssd,resting_hr,sleep_duration_min,sleep_score,sleep_deep_pct,sleep_rem_pct,sleep_light_pct,sleep_awake_pct,"
    "sleep_bedtime,sleep_wakeup,spo2_pct,skin_temp,skin_temp_deviation_c,recovery_score,readiness_score,strain_score,"
    "sleep_need_min,sleep_debt_min"
)


def _finite_recovery_score(row: Optional[dict]) -> Optional[float]:
    if not row:
        return None
    try:
        v = row.get("recovery_score")
        if v is None:
            return None
        fv = float(v)
        return fv if np.isfinite(fv) else None
    except Exception:  # expected: non-numeric recovery_score -> None
        return None


def _fetch_timezone_offset_min(db: Client, athlete_id: str) -> int:
    res = (
        db.table("athletes")
        .select("timezone_offset_min")
        .eq("id", athlete_id)
        .maybe_single()
        .execute()
    )
    if res and res.data:
        try:
            return int(res.data.get("timezone_offset_min") or 0)
        except Exception:  # expected: bad timezone_offset_min -> 0
            pass
    return 0


async def _athlete_timezone_offset(db: Any, athlete_id: str) -> int:
    """
    The athlete's UTC offset (clamped like time_utils), read with run_supabase_call's
    transient retries. Any failure that is left, the 10 s timeout included, means UTC
    (logged), the same fallback the local-today lookup always had.
    """
    from app.services.time_utils import coerce_timezone_offset_min

    try:
        raw = await run_supabase_call(lambda: _fetch_timezone_offset_min(db, athlete_id))
    except Exception:
        logger.warning("[analysis] timezone offset lookup failed athlete_id=%s; using UTC", athlete_id, exc_info=True)
        return 0
    return coerce_timezone_offset_min(raw)


def _row_wake_epoch_s(row: dict, timezone_offset_min: int) -> Optional[float]:
    wakeup = row.get("sleep_wakeup")
    if isinstance(wakeup, str) and wakeup.strip():
        try:
            dt = datetime.fromisoformat(wakeup.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except Exception:  # expected: unparseable sleep_wakeup, fall back to date
            pass
    date_str = str(row.get("date") or "")[:10]
    if not date_str:
        return None
    try:
        midnight_utc = datetime.fromisoformat(f"{date_str}T00:00:00").replace(tzinfo=timezone.utc)
        return midnight_utc.timestamp() - (timezone_offset_min * 60)
    except Exception:  # expected: bad date -> None
        return None


def _resolve_current_recovery_state(
    db: Client,
    athlete_id: str,
    day: date,
    today_row: Optional[dict],
    timezone_offset_min: Optional[int] = None,
) -> Dict[str, Any]:
    """Resolve effective recovery row for `day` (carry-forward when today's sleep not landed)."""
    day_str = day.isoformat()
    offset = timezone_offset_min if timezone_offset_min is not None else _fetch_timezone_offset_min(db, athlete_id)

    has_today_row = _finite_recovery_score(today_row) is not None
    effective: Optional[dict] = today_row if has_today_row else None
    carried_forward = False

    if effective is None:
        prior_res = (
            db.table("biometrics")
            .select(_BIOMETRICS_CONTEXT_SELECT)
            .eq("athlete_id", athlete_id)
            .lte("date", day_str)
            .order("date", desc=True)
            .limit(14)
            .execute()
        )
        for row in (prior_res.data if prior_res else None) or []:
            if _finite_recovery_score(row) is not None:
                effective = row
                carried_forward = str(row.get("date") or "")[:10] != day_str
                break

    age_hours: Optional[float] = None
    is_stale = False
    if effective:
        wake_s = _row_wake_epoch_s(effective, offset)
        if wake_s is not None:
            # Age as of the selected day, not as of now: a past day's own row (a night from
            # last week) is that day's data, not stale data, and was shown as "missing".
            now_s = datetime.now(timezone.utc).timestamp()
            day_end_s = (
                datetime.fromisoformat(f"{(day + timedelta(days=1)).isoformat()}T00:00:00")
                .replace(tzinfo=timezone.utc)
                .timestamp()
                - offset * 60
            )
            ref_s = min(now_s, day_end_s)
            age_hours = max(0.0, (ref_s - wake_s) / 3600.0)
            is_stale = age_hours > _STALE_AFTER_HOURS

    source_date = str(effective.get("date") or "")[:10] if effective else None

    return {
        "context_day": day_str,
        "has_today_row": has_today_row,
        "carried_forward": carried_forward,
        "is_stale": is_stale,
        "source_date": source_date,
        "age_hours": round(age_hours, 1) if age_hours is not None else None,
        "effective_row": effective,
    }


def _biometrics_payload_for_context(today_row: Optional[dict], recovery_state: Dict[str, Any]) -> Dict[str, Any]:
    """LLM-facing biometrics block: effective carry-forward when fresh; unavailable when stale/absent."""
    effective = recovery_state.get("effective_row")
    if recovery_state.get("is_stale") or not effective:
        return {"available": False, "context_day": recovery_state.get("context_day")}
    payload = dict(effective)
    if recovery_state.get("carried_forward"):
        payload["carried_forward"] = True
        payload["context_day"] = recovery_state.get("context_day")
    return payload


def _q_biometrics_today(db: Client, athlete_id: str, day_str: str, select: str) -> Optional[dict]:
    res = (
        db.table("biometrics")
        .select(select)
        .eq("athlete_id", athlete_id)
        .eq("date", day_str)
        .maybe_single()
        .execute()
    )
    return res.data if res else None


def _q_biometrics_baseline_rows(db: Client, athlete_id: str, day: date) -> list[dict]:
    # Prior 30 days baseline window (exclude selected day).
    base_start = (day - timedelta(days=30)).isoformat()
    base_end = (day - timedelta(days=1)).isoformat()
    res = (
        db.table("biometrics")
        .select("date,hrv_rmssd,resting_hr,sleep_score,spo2_pct,skin_temp")
        .eq("athlete_id", athlete_id)
        .gte("date", base_start)
        .lte("date", base_end)
        .order("date")
        .execute()
    )
    return (res.data if res else None) or []


def _q_tss_day(db: Client, athlete_id: str, day_str: str, select: str) -> Optional[dict]:
    res = (
        db.table("tss_history")
        .select(select)
        .eq("athlete_id", athlete_id)
        .eq("date", day_str)
        .maybe_single()
        .execute()
    )
    return res.data if res else None


def _q_tss_window(db: Client, athlete_id: str, start_str: str, end_str: str) -> list[dict]:
    res = (
        db.table("tss_history")
        .select("date,daily_tss,ctl,atl,tsb")
        .eq("athlete_id", athlete_id)
        .gte("date", start_str)
        .lte("date", end_str)
        .order("date")
        .execute()
    )
    return (res.data if res else None) or []


async def _offset_or_fetch(db: Client, athlete_id: str, timezone_offset_min: Optional[int]) -> int:
    # Same lookup as the default-day path (_resolve_day_and_offset), so an explicit ?day=
    # and the default day agree on staleness.
    if timezone_offset_min is not None:
        return timezone_offset_min
    return await _athlete_timezone_offset(db, athlete_id)


async def _recovery_state_async(
    db: Client, athlete_id: str, day: date, today_row: Optional[dict], timezone_offset_min: int
) -> Dict[str, Any]:
    # With the offset known, only the carry-forward lookup (today's score missing) does I/O.
    if _finite_recovery_score(today_row) is not None:
        return _resolve_current_recovery_state(db, athlete_id, day, today_row, timezone_offset_min=timezone_offset_min)
    return await run_supabase_call(
        lambda: _resolve_current_recovery_state(db, athlete_id, day, today_row, timezone_offset_min=timezone_offset_min)
    )


def _current_recovery_state_summary(recovery_state: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "has_today_row": recovery_state.get("has_today_row"),
        "carried_forward": recovery_state.get("carried_forward"),
        "is_stale": recovery_state.get("is_stale"),
        "source_date": recovery_state.get("source_date"),
        "age_hours": recovery_state.get("age_hours"),
    }


def _build_biometrics_context(
    day: date,
    b: Optional[dict],
    recovery_state: Dict[str, Any],
    base_rows: list[dict],
    prior_load: Optional[dict],
) -> Dict[str, Any]:
    day_str = day.isoformat()
    effective = recovery_state.get("effective_row") if not recovery_state.get("is_stale") else None

    # 7-day EWMA z-scores for HRV/RHR (baseline excludes today, since base_rows is
    # the prior 30-day window). These are also surfaced to the LLM context so
    # narrative analyses can mention z-score deviations explicitly.
    metric_row = effective or b
    today_hrv = (metric_row or {}).get("hrv_rmssd") if metric_row else None
    today_rhr = (metric_row or {}).get("resting_hr") if metric_row else None
    hrv_z, hrv_base_7d, hrv_sd_7d = _zscore_for(base_rows, "hrv_rmssd", float(today_hrv) if today_hrv is not None else None)
    rhr_z, rhr_base_7d, rhr_sd_7d = _zscore_for(base_rows, "resting_hr", float(today_rhr) if today_rhr is not None else None)

    return {
        "day": day_str,
        "biometrics": _biometrics_payload_for_context(b, recovery_state),
        "current_recovery_state": _current_recovery_state_summary(recovery_state),
        "baselines_30d": {
            "hrv_rmssd": _baseline_30d(base_rows, "hrv_rmssd"),
            "resting_hr": _baseline_30d(base_rows, "resting_hr"),
            "sleep_score": _baseline_30d(base_rows, "sleep_score"),
            "spo2_pct": _baseline_30d(base_rows, "spo2_pct"),
            "skin_temp": _baseline_30d(base_rows, "skin_temp"),
        },
        "ewma_7d": {
            "hrv_baseline_7d": hrv_base_7d,
            "hrv_sd_7d": hrv_sd_7d,
            "hrv_z": hrv_z,
            "rhr_baseline_7d": rhr_base_7d,
            "rhr_sd_7d": rhr_sd_7d,
            "rhr_z": rhr_z,
        },
        "sleep_debt_min": (metric_row or {}).get("sleep_debt_min") if metric_row else None,
        "prior_day_load": prior_load or {"available": False},
    }


def _build_training_load_context(end_day: date, rows: list[dict]) -> Dict[str, Any]:
    end_str = end_day.isoformat()
    start_str = (end_day - timedelta(days=6)).isoformat()

    weekly_tss = 0.0
    for r in rows:
        try:
            weekly_tss += float(r.get("daily_tss") or 0.0)
        except Exception:  # expected: non-numeric daily_tss, skip it
            pass

    first = rows[0] if rows else {}
    last = rows[-1] if rows else {}

    def _f(v: Any) -> Optional[float]:
        try:
            if v is None:
                return None
            return float(v)
        except Exception:  # expected: non-numeric -> None
            return None

    trend = {
        "ctl_delta_7d": None if not rows else (_f(last.get("ctl")) - _f(first.get("ctl")) if _f(last.get("ctl")) is not None and _f(first.get("ctl")) is not None else None),
        "atl_delta_7d": None if not rows else (_f(last.get("atl")) - _f(first.get("atl")) if _f(last.get("atl")) is not None and _f(first.get("atl")) is not None else None),
        "tsb_delta_7d": None if not rows else (_f(last.get("tsb")) - _f(first.get("tsb")) if _f(last.get("tsb")) is not None and _f(first.get("tsb")) is not None else None),
    }

    return {
        "end_day": end_str,
        "window_start": start_str,
        "weekly_tss": round(float(weekly_tss), 2),
        "current": {
            "date": last.get("date"),
            "ctl": _f(last.get("ctl")),
            "atl": _f(last.get("atl")),
            "tsb": _f(last.get("tsb")),
        },
        "trend": trend,
        "series": rows[-7:],
    }


async def _load_biometrics_context(
    db: Client, athlete_id: str, day: date, timezone_offset_min: Optional[int] = None
) -> Dict[str, Any]:
    """Reads run concurrently; only the carry-forward lookup (if needed) waits on today's row."""
    day_str = day.isoformat()
    prev_day_str = (day - timedelta(days=1)).isoformat()
    b, base_rows, prior_load, offset = await gather_or_cancel(
        run_supabase_call(lambda: _q_biometrics_today(db, athlete_id, day_str, _BIOMETRICS_CONTEXT_SELECT)),
        run_supabase_call(lambda: _q_biometrics_baseline_rows(db, athlete_id, day)),
        run_supabase_call(lambda: _q_tss_day(db, athlete_id, prev_day_str, "date,daily_tss,atl,ctl,tsb")),
        _offset_or_fetch(db, athlete_id, timezone_offset_min),
    )
    recovery_state = await _recovery_state_async(db, athlete_id, day, b, offset)
    return _build_biometrics_context(day, b, recovery_state, base_rows, prior_load)


async def _load_strain_context(
    db: Client, athlete_id: str, day: date, timezone_offset_min: Optional[int] = None
) -> Dict[str, Any]:
    day_str = day.isoformat()
    bio_today, pmc, offset = await gather_or_cancel(
        run_supabase_call(
            lambda: _q_biometrics_today(
                db,
                athlete_id,
                day_str,
                "date,strain_score,recovery_score,readiness_score,sleep_score,hrv_rmssd,resting_hr,sleep_duration_min,sleep_wakeup",
            )
        ),
        run_supabase_call(lambda: _q_tss_day(db, athlete_id, day_str, "date,ctl,atl,tsb,daily_tss")),
        _offset_or_fetch(db, athlete_id, timezone_offset_min),
    )
    recovery_state = await _recovery_state_async(db, athlete_id, day, bio_today, offset)

    return {
        "day": day_str,
        "biometrics": _biometrics_payload_for_context(bio_today, recovery_state),
        "current_recovery_state": _current_recovery_state_summary(recovery_state),
        "pmc": pmc or {"available": False},
    }


async def _load_training_load_context(db: Client, athlete_id: str, end_day: date) -> Dict[str, Any]:
    start_str = (end_day - timedelta(days=6)).isoformat()
    rows = await run_supabase_call(lambda: _q_tss_window(db, athlete_id, start_str, end_day.isoformat()))
    return _build_training_load_context(end_day, rows)


async def _load_dashboard_context(
    db: Client, athlete_id: str, day: date, timezone_offset_min: Optional[int] = None
) -> Dict[str, Any]:
    """
    Dashboard needs a blended snapshot of today's core metrics:
    readiness/recovery + sleep + HRV/RHR + training load (CTL/ATL/TSB, weekly TSS).
    """
    biom, load = await gather_or_cancel(
        _load_biometrics_context(db, athlete_id, day, timezone_offset_min),
        _load_training_load_context(db, athlete_id, day),
    )
    # Keep the payload compact and explicit for the LLM.
    return {
        "day": day.isoformat(),
        "biometrics": biom,
        "training_load": load,
    }


def _load_zones_context(db: Client, athlete_id: str, window_start: str, window_end: str, sport: str) -> Dict[str, Any]:
    def _parse_dt(val: Any) -> Optional[datetime]:
        if not val:
            return None
        try:
            s = str(val)
            # Supabase often returns `...Z` timestamps.
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            return datetime.fromisoformat(s)
        except Exception:  # expected: unparseable timestamp -> None
            return None

    sport_norm = (sport or "all").strip().lower()
    sport_aliases: dict[str, set[str]] = {
        "run": {"run", "running"},
        "bike": {"bike", "cycling", "ride"},
        "strength": {"strength", "strength_training", "gym"},
    }
    allowed_sports = sport_aliases.get(sport_norm, {sport_norm}) if sport_norm != "all" else None

    # Treat window as inclusive day bounds.
    start_ts = f"{str(window_start)[:10]}T00:00:00"
    end_ts = f"{str(window_end)[:10]}T23:59:59.999999"

    res = (
        db.table("workouts")
        .select(
            "started_at,ended_at,sport,hr_zone_1_pct,hr_zone_2_pct,hr_zone_3_pct,hr_zone_4_pct,hr_zone_5_pct"
        )
        .eq("athlete_id", athlete_id)
        .gte("started_at", start_ts)
        .lte("started_at", end_ts)
        .order("started_at")
        .execute()
    )
    rows = (res.data if res else None) or []

    if allowed_sports is not None:
        filtered: list[dict] = []
        for r in rows:
            s = (r.get("sport") or "").strip().lower()
            if s and s in allowed_sports:
                filtered.append(r)
        rows = filtered

    total_workouts = len(rows)
    workouts_with_zone_data = 0

    zone_weighted_sum = {"z1": 0.0, "z2": 0.0, "z3": 0.0, "z4": 0.0, "z5": 0.0}
    zone_weight_total = 0.0
    total_duration_min = 0.0

    for r in rows:
        started = _parse_dt(r.get("started_at"))
        ended = _parse_dt(r.get("ended_at"))
        dur_min = 0.0
        if started and ended:
            ms = (ended - started).total_seconds() * 1000.0
            if ms > 0:
                dur_min = ms / 60000.0
        total_duration_min += dur_min

        z1 = _n(r.get("hr_zone_1_pct"))
        if z1 is None:
            continue
        workouts_with_zone_data += 1

        z2 = _n(r.get("hr_zone_2_pct")) or 0.0
        z3 = _n(r.get("hr_zone_3_pct")) or 0.0
        z4 = _n(r.get("hr_zone_4_pct")) or 0.0
        z5 = _n(r.get("hr_zone_5_pct")) or 0.0

        # Weighted across workouts by workout duration (fallback weight=1 if duration missing).
        w = dur_min if dur_min > 0 else 1.0
        zone_weight_total += w
        zone_weighted_sum["z1"] += w * float(z1)
        zone_weighted_sum["z2"] += w * float(z2)
        zone_weighted_sum["z3"] += w * float(z3)
        zone_weighted_sum["z4"] += w * float(z4)
        zone_weighted_sum["z5"] += w * float(z5)

    if zone_weight_total <= 0:
        zone_distribution: dict[str, Optional[float]] = {"z1": None, "z2": None, "z3": None, "z4": None, "z5": None}
    else:
        zone_distribution = {
            k: round(v / zone_weight_total, 1)
            for k, v in zone_weighted_sum.items()
        }

    return {
        "window_start": str(window_start)[:10],
        "window_end": str(window_end)[:10],
        "sport": sport_norm,
        "total_workouts": total_workouts,
        "workouts_with_zone_data": workouts_with_zone_data,
        "zone_distribution": zone_distribution,
        "total_duration_min": round(float(total_duration_min), 1),
    }


def _prompt(analysis_type: str, context: Dict[str, Any]) -> str:
    return _base_prompt(analysis_type, context).replace("Rules:\n", "Rules:\n" + _PLAIN_WORDS_RULES, 1)


def _base_prompt(analysis_type: str, context: Dict[str, Any]) -> str:
    # Tight output rules: 1–2 sentences, no lists, cite at least one metric from context.
    # We embed JSON so the model can quote exact numbers.
    if analysis_type == "strain":
        return (
            "You are Astraphe AI, a sports performance analyst.\n"
            "Task: Write a concise 1-2 sentence analysis of today's strain/load status with a takeaway and a next-step.\n"
            "Rules:\n"
            "- Output 1-2 sentences only. No bullets, no headings, no emojis.\n"
            "- Cite at least one exact metric from the JSON: strain_score, recovery_score, sleep_score, CTL, ATL, or TSB.\n"
            "- Interpret strain_score on a 0-100 scale: 0-33 = light/recovery, 34-66 = moderate, 67-100 = high/taxing.\n"
            "- If strain_score is below 34, describe it as light or low load. Do not call it significant, heavy, taxing, high load, or intense.\n"
            "- Interpret recovery_score on a 0-100 scale: 75-100 = recovered, 50-74 = moderate, 25-49 = fatigued, 0-24 = depleted.\n"
            "- Interpret TSB precisely: -10 to +25 = productive/fresh/good form, -30 to -10 = build-phase fatigue, below -30 = overreaching risk.\n"
            "- For TSB between -10 and +25, do not call it overload, an overload phase, or a fatigue phase.\n"
            "- If data is missing, say what is missing in one sentence.\n\n"
            f"AnalysisType: {analysis_type}\n"
            f"ContextJSON: {context}\n"
        )

    if analysis_type == "workout":
        return (
            "You are Astraphe AI, a sports performance analyst.\n"
            "Task: Write a concise 1–2 sentence analysis for this specific workout that includes a takeaway and a next-step.\n"
            "Rules:\n"
            "- Output 1–2 sentences only. No bullets, no headings, no emojis.\n"
            "- If you mention duration, convert duration_secs to minutes or hours+minutes (e.g., 45 min, 1h 15m). Do not quote raw seconds.\n"
            "- Mention at least one specific metric value from the JSON (TSS, strain_score, avg_hr/max_hr, avg_power/normalized_power/max_power in watts, duration_secs, distance_meters, elevation_gain_meters).\n"
            "- Interpret the effort (easy/moderate/hard) using the metrics, not generic praise.\n"
            "- Include one actionable next step (e.g., keep it easy tomorrow, add carbs/hydration, include strides, schedule a recovery day) that matches the inferred effort.\n"
            "- If key workout metrics are missing (TSS or strain_score and either HR or duration), say what is missing in one sentence.\n\n"
            f"AnalysisType: {analysis_type}\n"
            f"ContextJSON: {context}\n"
        )

    if analysis_type == "time_in_zones":
        return (
            "You are Astraphe AI, a sports performance analyst.\n"
            "Task: Write a concise 1–2 sentence analysis of the athlete's time-in-zones distribution for the selected window.\n"
            "Rules:\n"
            "- Output 1–2 sentences only. No bullets, no headings, no emojis.\n"
            "- Cite at least one zone percentage from the JSON (e.g., z2 48%).\n"
            "- Comment on aerobic base vs intensity ratio (e.g., polarized, pyramidal, threshold-heavy).\n"
            "- If zone data is missing, say what is missing in one sentence.\n\n"
            f"AnalysisType: {analysis_type}\n"
            f"ContextJSON: {context}\n"
        )

    if analysis_type == "dashboard_summary":
        return (
            "You are Astraphe AI, a sports performance analyst.\n"
            "Task: Write a concise 1-2 sentence dashboard summary with a takeaway and a next-step.\n"
            "Rules:\n"
            "- Output 1-2 sentences only. No bullets, no headings, no emojis.\n"
            "- Do not include a salutation or time-of-day greeting such as Good morning, Good afternoon, or Good evening.\n"
            "- Mention at least one specific metric value from the JSON (e.g., recovery score, sleep score, HRV, RHR, CTL, ATL, TSB, weekly TSS).\n"
            "- If data is missing, say what is missing in one sentence.\n\n"
            f"AnalysisType: {analysis_type}\n"
            f"ContextJSON: {context}\n"
        )

    return (
        "You are Astraphe AI, a sports performance analyst.\n"
        "Task: Write a concise 1–2 sentence analysis for the athlete.\n"
        "Rules:\n"
        "- Output 1–2 sentences only. No bullets, no headings, no emojis.\n"
        "- Mention at least one specific metric value from the JSON (e.g., HRV, RHR, sleep score, CTL/ATL/TSB, TSS).\n"
        "- If data is missing, say what is missing in one sentence.\n\n"
        f"AnalysisType: {analysis_type}\n"
        f"ContextJSON: {context}\n"
    )


def _day_label(day: Any) -> str:
    """'Mon 7 Dec' for an ISO day, as the app names days; 'the selected day' without one."""
    try:
        d = date.fromisoformat(str(day)[:10])
    except Exception:  # expected: bad/missing day -> generic label
        return "the selected day"
    return f"{d:%a} {d.day} {d:%b}"


def _n(v: Any) -> Optional[float]:
    try:
        if v is None:
            return None
        return float(v)
    except Exception:  # expected: non-numeric -> None
        return None


def _fmt_num(v: Optional[float], decimals: int = 2) -> str:
    if v is None:
        return ""
    fv = float(v)
    if fv.is_integer():
        return str(int(fv))
    return f"{fv:.{decimals}f}".rstrip("0").rstrip(".")


def _fmt_signed(v: Optional[float], decimals: int = 2) -> str:
    if v is None:
        return ""
    return f"{float(v):+.{decimals}f}".rstrip("0").rstrip(".")


def _strip_leading_time_of_day_greeting(text: str | None) -> str:
    cleaned = _TIME_OF_DAY_GREETING_RE.sub("", (text or "").strip(), count=1).lstrip()
    if not cleaned:
        return cleaned
    return cleaned[:1].upper() + cleaned[1:]


def _strain_label(strain_score: Optional[float]) -> Optional[str]:
    if strain_score is None:
        return None
    if strain_score < 34:
        return "light"
    if strain_score < 67:
        return "moderate"
    return "high"


def _analysis_fingerprint(analysis_type: str, context: Dict[str, Any]) -> str:
    policy_version = _ANALYSIS_PROMPT_POLICY_VERSION.get(analysis_type)
    if policy_version is None:
        return fingerprint_context(context)
    return fingerprint_context(
        {
            "analysis_type": analysis_type,
            "policy_version": policy_version,
            "context": context,
        }
    )


def _violates_strain_policy(text: str, context: Dict[str, Any]) -> bool:
    if not text:
        return True

    ctx = context or {}
    biom = ctx.get("biometrics") or {}
    pmc = ctx.get("pmc") or {}
    strain_score = _n(biom.get("strain_score"))
    tsb = _n(pmc.get("tsb"))
    low = text.lower()

    if strain_score is not None and strain_score < 34:
        low_strain_forbidden = (
            "significant training load",
            "significant load",
            "heavy load",
            "taxing",
            "high strain",
            "high load",
            "intense load",
            "substantial load",
        )
        if any(term in low for term in low_strain_forbidden):
            return True

    if tsb is not None and -10 <= tsb <= 25:
        fresh_tsb_forbidden = (
            "productive overload",
            "overload phase",
            "overload",
            "fatigue phase",
            "sustainable fatigue",
            "manageable threshold",
        )
        if any(term in low for term in fresh_tsb_forbidden):
            return True

    return False


def _sanitize_analysis_content(analysis_type: str, context: Dict[str, Any], text: str) -> str:
    if analysis_type == "strain" and _violates_strain_policy(text, context):
        return _fallback_content(analysis_type, context)
    if analysis_type == "dashboard_summary":
        return _strip_leading_time_of_day_greeting(text)
    return text


def _fallback_content(analysis_type: str, context: Dict[str, Any]) -> str:
    """
    Deterministic backup copy so insights render consistently even when the user
    isn't eligible for Gemini (tier gating) or when the model returns empty.
    Must be 1–2 sentences, no lists.
    """
    ctx = context or {}

    if analysis_type == "time_in_zones":
        dist = (ctx.get("zone_distribution") or {}) if isinstance(ctx, dict) else {}
        z1 = _n(dist.get("z1"))
        z2 = _n(dist.get("z2"))
        z3 = _n(dist.get("z3"))
        z4 = _n(dist.get("z4"))
        z5 = _n(dist.get("z5"))

        with_data = ctx.get("workouts_with_zone_data")
        total = ctx.get("total_workouts")
        if z1 is None or z2 is None or z3 is None or z4 is None or z5 is None:
            return (
                "Zone insight is limited because your workouts are missing heart-rate zone distribution data "
                f"({with_data or 0} of {total or 0} sessions have zone data)."
            )

        low = float(z1) + float(z2)
        high = float(z4) + float(z5)
        if low > 75:
            return f"Your training is predominantly aerobic (Z1+Z2 {round(low)}%), which supports base development with limited high-intensity exposure."
        if high > 30:
            return f"Your week is carrying a high intensity load (Z4+Z5 {round(high)}%), so manage recovery and avoid stacking too many hard days."
        return f"Your zone balance is fairly mixed (Z2 {round(z2)}%, Z4 {round(z4)}%), suggesting a moderate distribution of aerobic and harder work."

    if analysis_type == "workout":
        def _i(v: Any) -> Optional[int]:
            try:
                if v is None:
                    return None
                return int(v)
            except Exception:  # expected: non-numeric -> None
                return None

        sport = ctx.get("sport")
        title = ctx.get("title")
        duration_secs = _i(ctx.get("duration_secs"))
        tss = _n(ctx.get("tss"))
        strain = _n(ctx.get("strain_score"))
        avg_hr = _n(ctx.get("avg_hr"))
        max_hr = _n(ctx.get("max_hr"))
        avg_power = _n(ctx.get("avg_power"))
        max_power = _n(ctx.get("max_power"))
        dist_m = _n(ctx.get("distance_meters"))

        key_present = any(v is not None for v in (duration_secs, tss, strain, avg_hr, avg_power))
        if not key_present:
            return "Workout insight is limited because key metrics (duration, TSS/strain, HR, or power) are missing for this activity."

        label = title or sport or "workout"
        if isinstance(label, str):
            label = label.strip()
        if not label:
            label = "workout"

        def _duration_phrase(secs: Optional[int]) -> Optional[str]:
            if secs is None:
                return None
            s = max(0, int(secs))
            h = s // 3600
            m = (s % 3600) // 60
            if h > 0:
                return f"{h}h {m}m"
            return f"{max(0, m)} min"

        dur_phrase = _duration_phrase(duration_secs)
        tss_i = round(float(tss)) if tss is not None else None
        strain_i = round(float(strain)) if strain is not None else None
        avg_hr_i = round(float(avg_hr)) if avg_hr is not None else None
        max_hr_i = round(float(max_hr)) if max_hr is not None else None

        # Simple deterministic effort heuristic (bounded 0-100 scores).
        effort = None
        if strain_i is not None:
            effort = "easy" if strain_i < 34 else "moderate" if strain_i < 67 else "hard"
        elif tss_i is not None:
            effort = "easy" if tss_i < 40 else "moderate" if tss_i < 80 else "hard"

        metric_bits: list[str] = []
        if dur_phrase:
            metric_bits.append(dur_phrase)
        if strain_i is not None:
            metric_bits.append(f"strain {strain_i}")
        if tss_i is not None:
            metric_bits.append(f"TSS {tss_i}")
        if avg_hr_i is not None and max_hr_i is not None:
            metric_bits.append(f"HR {avg_hr_i}/{max_hr_i} bpm")
        elif avg_hr_i is not None:
            metric_bits.append(f"avg HR {avg_hr_i} bpm")
        if avg_power is not None:
            metric_bits.append(f"avg power {round(float(avg_power))} W")
        if dist_m is not None:
            km = float(dist_m) / 1000.0
            metric_bits.append(f"{round(km, 1)} km" if km >= 1 else f"{round(float(dist_m))} m")

        summary = ", ".join(metric_bits[:3]) if metric_bits else "available workout metrics"

        if effort == "easy":
            next_step = "Keep the next session easy or take a recovery day to consolidate the work."
        elif effort == "hard":
            next_step = "Prioritize carbs, hydration, and sleep, and keep tomorrow low intensity."
        elif effort == "moderate":
            next_step = "You can follow with easy aerobic volume; avoid stacking another hard day back-to-back."
        else:
            next_step = "Use how you feel to guide intensity next; more complete HR/power data will sharpen this insight."

        s1 = f"Your {label} looks like an {effort or 'steady'} session ({summary})."
        s2 = next_step
        return f"{s1} {s2}".strip()

    if analysis_type == "dashboard_summary":
        biom_block = (ctx.get("biometrics") or {}) if isinstance(ctx, dict) else {}
        load_block = (ctx.get("training_load") or {}) if isinstance(ctx, dict) else {}

        b = (biom_block.get("biometrics") or {}) if isinstance(biom_block, dict) else {}
        if isinstance(b, dict) and b.get("available") is False:
            crs = (biom_block.get("current_recovery_state") or {}) if isinstance(biom_block, dict) else {}
            if crs.get("is_stale"):
                return (
                    "Your dashboard summary reflects older recovery data. "
                    "Sync your device for an updated read on sleep and recovery."
                )
        bases = (biom_block.get("baselines_30d") or {}) if isinstance(biom_block, dict) else {}
        cur = (load_block.get("current") or {}) if isinstance(load_block, dict) else {}

        recovery = _n(b.get("recovery_score"))
        sleep_score = _n(b.get("sleep_score"))
        sleep_min = _n(b.get("sleep_duration_min"))
        hrv = _n(b.get("hrv_rmssd"))
        rhr = _n(b.get("resting_hr"))
        ctl = _n(cur.get("ctl"))
        atl = _n(cur.get("atl"))
        tsb = _n(cur.get("tsb"))
        weekly_tss = _n(load_block.get("weekly_tss"))

        hrv_base = _n(bases.get("hrv_rmssd"))
        rhr_base = _n(bases.get("resting_hr"))

        if all(v is None for v in (recovery, sleep_score, sleep_min, hrv, rhr, ctl, atl, tsb, weekly_tss)):
            return "Your dashboard summary isn't available yet because your biometrics and training load metrics haven't synced."

        parts: list[str] = []
        if recovery is not None:
            parts.append(f"recovery {round(recovery)}/100")
        if sleep_score is not None:
            parts.append(f"sleep {round(sleep_score)}%")
        if sleep_min is not None:
            parts.append(f"{round(sleep_min)} min asleep")
        if hrv is not None and hrv_base is not None:
            parts.append(f"HRV {round(hrv)} vs {round(hrv_base)}")
        elif hrv is not None:
            parts.append(f"HRV {round(hrv)}")
        if rhr is not None and rhr_base is not None:
            parts.append(f"RHR {round(rhr)} vs {round(rhr_base)}")
        elif rhr is not None:
            parts.append(f"RHR {round(rhr)}")
        if tsb is not None:
            parts.append(f"TSB {round(tsb)}")
        if weekly_tss is not None:
            parts.append(f"weekly TSS {round(weekly_tss)}")

        summary = ", ".join(parts) if parts else "today's key metrics"

        # Heuristic guidance that blends recovery + load.
        if (recovery is not None and recovery < 34) or (tsb is not None and tsb < -20):
            return f"You're showing fatigue today ({summary}); keep intensity low and focus on sleep/recovery to rebound."
        if (recovery is not None and recovery >= 67) and (tsb is None or tsb > -10):
            return f"You look ready to train ({summary}); it’s a good day for a quality session if you keep overall volume controlled."
        return f"Your signals are mixed but workable ({summary}); keep training controlled and use how you feel to decide intensity."

    if analysis_type == "training_load":
        cur = ctx.get("current") or {}
        weekly_tss = _n(ctx.get("weekly_tss"))
        ctl = _n(cur.get("ctl"))
        atl = _n(cur.get("atl"))
        tsb = _n(cur.get("tsb"))

        if weekly_tss is None and ctl is None and atl is None and tsb is None:
            return "Training-load insight isn't available yet because your TSS/PMC history hasn't synced."

        bits: list[str] = []
        if weekly_tss is not None:
            bits.append(f"weekly TSS {round(weekly_tss)}")
        if ctl is not None and atl is not None and tsb is not None:
            bits.append(f"CTL {round(ctl)}, ATL {round(atl)}, TSB {round(tsb)}")
        summary = ", ".join(bits) if bits else "your recent load metrics"

        if tsb is not None and tsb < -20:
            return f"Your load shows high fatigue ({summary}); keep intensity low and prioritize recovery so ATL can come down safely."
        if tsb is not None and tsb > 10:
            return f"You look fresh ({summary}); consider a quality session if sleep and recovery feel solid."
        return f"Your load looks stable ({summary}); stay consistent and adjust volume if soreness or sleep quality trends down."

    biom = ctx.get("biometrics") or {}
    baselines = ctx.get("baselines_30d") or {}

    hrv = _n(biom.get("hrv_rmssd"))
    rhr = _n(biom.get("resting_hr"))
    sleep_score = _n(biom.get("sleep_score"))
    recovery_score = _n(biom.get("recovery_score"))
    strain_score = _n(biom.get("strain_score"))

    hrv_base = _n(baselines.get("hrv_rmssd"))
    rhr_base = _n(baselines.get("resting_hr"))
    sleep_base = _n(baselines.get("sleep_score"))

    if analysis_type == "recovery":
        if recovery_score is None and hrv is None and rhr is None:
            return "Recovery insight isn't available yet because today's recovery/HRV/RHR data is missing."
        parts: list[str] = []
        if recovery_score is not None:
            parts.append(f"recovery {round(recovery_score)}")
        if hrv is not None and hrv_base is not None:
            parts.append(f"HRV {round(hrv)} vs {round(hrv_base)}")
        elif hrv is not None:
            parts.append(f"HRV {round(hrv)}")
        if rhr is not None and rhr_base is not None:
            parts.append(f"RHR {round(rhr)} vs {round(rhr_base)}")
        elif rhr is not None:
            parts.append(f"RHR {round(rhr)}")
        s = ", ".join(parts) if parts else "today's recovery signals"
        if recovery_score is not None and recovery_score < 34:
            return f"Your recovery looks suppressed ({s}); choose easy aerobic work or rest and focus on sleep quality tonight."
        if recovery_score is not None and recovery_score >= 67:
            return f"Your recovery looks strong ({s}); you're likely ready for a higher-quality session if training load is reasonable."
        return f"Your recovery is moderate ({s}); keep training controlled and scale intensity based on how you feel."

    if analysis_type == "sleep":
        # Only the selected night's own sleep: a row carried forward from an earlier day
        # describes a different night.
        dur = _n(biom.get("sleep_duration_min"))
        if biom.get("carried_forward") or (sleep_score is None and not dur):
            return f"Sleep insight is unavailable right now because {_day_label(ctx.get('day'))}'s sleep hasn't synced. Try again later."
        parts: list[str] = []
        if sleep_score is not None and sleep_base is not None:
            parts.append(f"sleep score {round(sleep_score)} vs {round(sleep_base)}")
        elif sleep_score is not None:
            parts.append(f"sleep score {round(sleep_score)}")
        if dur:
            mins = int(round(dur))
            parts.append(f"{mins // 60}h {mins % 60}m asleep")
        s = ", ".join(parts) if parts else "the night's sleep signals"
        if sleep_score is not None and sleep_score < 34:
            return f"Your sleep quality looks poor ({s}); keep intensity low today and target an earlier bedtime."
        if sleep_score is not None and sleep_score >= 67:
            return f"Your sleep looks solid ({s}); maintain your routine and use the extra recovery capacity for productive training."
        return f"Your sleep is moderate ({s}); watch for cumulative fatigue and prioritize consistency for the next 2–3 nights."

    if analysis_type == "strain":
        pmc = ctx.get("pmc") or {}
        ctl = _n(pmc.get("ctl"))
        atl = _n(pmc.get("atl"))
        tsb = _n(pmc.get("tsb"))
        recovery_score = _n(biom.get("recovery_score"))
        if strain_score is None and ctl is None and atl is None:
            return "Strain insight isn't available yet because today's strain/load data is missing."
        parts: list[str] = []
        if strain_score is not None:
            parts.append(f"strain {round(strain_score)}/100")
        if recovery_score is not None:
            parts.append(f"recovery {round(recovery_score)}/100")
        if ctl is not None and atl is not None and tsb is not None:
            parts.append(f"CTL {_fmt_num(ctl)}, ATL {_fmt_num(atl)}, TSB {_fmt_signed(tsb)}")
        elif tsb is not None:
            parts.append(f"TSB {_fmt_signed(tsb)}")
        s = ", ".join(parts) if parts else "today's load metrics"

        label = _strain_label(strain_score)
        if tsb is not None and tsb < -20:
            return f"Today's {label or 'current'} strain sits on top of elevated fatigue ({s}); prioritize low-intensity work and recovery behaviors."
        if strain_score is not None and strain_score < 34:
            if tsb is not None and -10 <= tsb <= 25:
                if recovery_score is not None and recovery_score >= 75:
                    return f"Today's strain is light ({s}), and your recovery/TSB show good form; you're well-positioned for planned quality work without treating today as a big load."
                return f"Today's strain is light ({s}), and your TSB shows good form; keep added work controlled unless a quality session is already planned."
            return f"Today's strain is light ({s}); keep the next work controlled and let recovery guide any added intensity."
        if strain_score is not None and strain_score >= 67:
            return f"High strain day ({s}); keep tomorrow easier unless recovery markers rebound."
        return f"Your strain is moderate ({s}); keep a steady aerobic focus and avoid stacking too many hard days."

    return "Insight isn't available yet because the required data hasn't synced."


def _get_or_compute(
    db: Client,
    athlete_id: str,
    tier: str,
    analysis_type: str,
    scope_key: str,
    context: Dict[str, Any],
    model_name: str,
    budget: Optional[_LlmBudget] = None,
) -> Dict[str, Any]:
    fp = _analysis_fingerprint(analysis_type, context)
    cached = get_cached_analysis(db, athlete_id, analysis_type, scope_key)
    premium = has_premium_access(tier)
    if analysis_cache_is_valid(cached, fp):
        if premium or (cached or {}).get("model") == "fallback":
            return {"content": cached.get("content"), "fingerprint": fp, "cached": True}
        # AI text cached while the account had premium (e.g. during a trial): a free
        # account gets the rule-based text. The cached analysis is kept for an upgrade.
        return {
            "content": _fallback_content(analysis_type, context),
            "fingerprint": fp,
            "cached": False,
            "note": "tier_not_eligible",
            "model": "fallback",
        }

    # Only trial/premium get Gemini-generated narrative analysis.
    if not premium:
        fb = _fallback_content(analysis_type, context)
        upsert_analysis(
            db=db,
            athlete_id=athlete_id,
            analysis_type=analysis_type,
            scope_key=scope_key,
            fingerprint=fp,
            content=fb,
            model="fallback",
        )
        return {
            "content": fb,
            "fingerprint": fp,
            "cached": False,
            "note": "tier_not_eligible",
            "model": "fallback",
        }

    if budget is not None and not budget.take():
        # Over the generation budget: serve the rule-based text, uncached, so a real
        # analysis is generated once the budget frees up.
        return {
            "content": _fallback_content(analysis_type, context),
            "fingerprint": fp,
            "cached": False,
            "note": "rate_limited",
            "model": "fallback",
        }

    try:
        text, used_model = generate_gemini_analysis(_prompt(analysis_type, context), model_name=model_name)
    except Exception as e:
        logger.warning(
            "[analysis] gemini_error type=%s scope=%s", analysis_type, scope_key, exc_info=True
        )
        fb = _fallback_content(analysis_type, context)
        failed_model = format_analysis_failure_model(model_name, "error_fallback", e)
        upsert_analysis(
            db=db,
            athlete_id=athlete_id,
            analysis_type=analysis_type,
            scope_key=scope_key,
            fingerprint=fp,
            content=fb,
            model=failed_model,
        )
        return {
            "content": fb,
            "fingerprint": fp,
            "cached": False,
            "note": "model_error_fallback",
            "model": failed_model,
        }

    final_text = _sanitize_analysis_content(analysis_type, context, (text or "").strip())
    if not final_text:
        fb = _fallback_content(analysis_type, context)
        empty_model = format_analysis_failure_model(
            used_model or model_name,
            "empty_fallback",
            "model returned empty text",
        )
        upsert_analysis(
            db=db,
            athlete_id=athlete_id,
            analysis_type=analysis_type,
            scope_key=scope_key,
            fingerprint=fp,
            content=fb,
            model=empty_model,
        )
        return {
            "content": fb,
            "fingerprint": fp,
            "cached": False,
            "model": empty_model,
            "note": "model_empty_fallback",
        }

    upsert_analysis(
        db=db,
        athlete_id=athlete_id,
        analysis_type=analysis_type,
        scope_key=scope_key,
        fingerprint=fp,
        content=final_text,
        model=used_model,
    )
    return {"content": final_text, "fingerprint": fp, "cached": False, "model": used_model}


@router.get("/recovery", dependencies=[Depends(require_ai_consents)])
async def recovery_analysis(
    day: Optional[str] = Query(None, description="YYYY-MM-DD"),
    athlete_id: str = Depends(get_current_athlete),
    tier: str = Depends(get_current_user_tier),
    model_name: str = Depends(get_current_gemini_analysis_model),
    db: Client = Depends(get_user_db),
):
    d, offset = await _resolve_day_and_offset(db, athlete_id, day)
    ctx = await _load_biometrics_context(db, athlete_id, d, offset)
    analysis = await run_llm_blocking(_get_or_compute, db, athlete_id, tier, "recovery", d.isoformat(), ctx, model_name=model_name, budget=_budget(athlete_id))
    return {"status": "success", "analysis": analysis}


@router.get("/sleep", dependencies=[Depends(require_ai_consents)])
async def sleep_analysis(
    day: Optional[str] = Query(None, description="YYYY-MM-DD"),
    athlete_id: str = Depends(get_current_athlete),
    tier: str = Depends(get_current_user_tier),
    model_name: str = Depends(get_current_gemini_analysis_model),
    db: Client = Depends(get_user_db),
):
    d, offset = await _resolve_day_and_offset(db, athlete_id, day)
    ctx = await _load_biometrics_context(db, athlete_id, d, offset)
    analysis = await run_llm_blocking(_get_or_compute, db, athlete_id, tier, "sleep", d.isoformat(), ctx, model_name=model_name, budget=_budget(athlete_id))
    return {"status": "success", "analysis": analysis}


@router.get("/strain", dependencies=[Depends(require_ai_consents)])
async def strain_analysis(
    day: Optional[str] = Query(None, description="YYYY-MM-DD"),
    athlete_id: str = Depends(get_current_athlete),
    tier: str = Depends(get_current_user_tier),
    model_name: str = Depends(get_current_gemini_analysis_model),
    db: Client = Depends(get_user_db),
):
    d, offset = await _resolve_day_and_offset(db, athlete_id, day)
    ctx = await _load_strain_context(db, athlete_id, d, offset)
    analysis = await run_llm_blocking(_get_or_compute, db, athlete_id, tier, "strain", d.isoformat(), ctx, model_name=model_name, budget=_budget(athlete_id))
    return {"status": "success", "analysis": analysis}


@router.get("/training-load", dependencies=[Depends(require_ai_consents)])
async def training_load_analysis(
    end_day: Optional[str] = Query(None, description="YYYY-MM-DD"),
    athlete_id: str = Depends(get_current_athlete),
    tier: str = Depends(get_current_user_tier),
    model_name: str = Depends(get_current_gemini_analysis_model),
    db: Client = Depends(get_user_db),
):
    d, _ = await _resolve_day_and_offset(db, athlete_id, end_day)
    ctx = await _load_training_load_context(db, athlete_id, d)
    analysis = await run_llm_blocking(_get_or_compute, db, athlete_id, tier, "training_load", d.isoformat(), ctx, model_name=model_name, budget=_budget(athlete_id))
    return {"status": "success", "analysis": analysis}


def _compute_and_store(
    db: Client,
    athlete_id: str,
    tier: str,
    analysis_type: str,
    scope_key: str,
    context: Dict[str, Any],
    model_name: str,
    budget: Optional[_LlmBudget] = None,
) -> None:
    """Synchronous worker for background regeneration. Errors are swallowed."""
    try:
        _get_or_compute(db, athlete_id, tier, analysis_type, scope_key, context, model_name=model_name, budget=budget)
    except Exception:
        logger.exception("[analysis] background_regen_error type=%s scope=%s", analysis_type, scope_key)


# get_cached_analysis already swallows query errors; this bounds how long the critical
# path waits for it.
_DASHBOARD_CACHE_READ_TIMEOUT_S = 10.0


async def _cached_dashboard_analysis(db: Client, athlete_id: str, scope_key: str) -> Optional[dict]:
    """
    Best effort, like get_cached_analysis itself: a timed-out (or otherwise failed) cache
    read means "no cached text", so dashboard-summary still returns its fast fallback
    instead of a 503.
    """
    try:
        return await run_supabase_call(
            lambda: get_cached_analysis(db, athlete_id, "dashboard_summary", scope_key),
            timeout=_DASHBOARD_CACHE_READ_TIMEOUT_S,
            retries=1,
        )
    except Exception:
        logger.warning("[analysis] dashboard cache read failed scope=%s; serving without cache", scope_key, exc_info=True)
        return None


def _recovery_date(ctx: Dict[str, Any]) -> Optional[str]:
    """
    The date of the biometrics row whose recovery, HRV and sleep numbers the summary context
    holds (today's, or last night's carried forward), or None when it holds none (no row, or
    only a stale one). The app shows the summary only when its own readiness card reads the
    same row: the summary and the card load separately, and the summary must never quote
    numbers the card says don't exist.
    """
    biom = ctx.get("biometrics") or {}
    payload = biom.get("biometrics") or {}
    if payload.get("available") is False:
        return None
    state = biom.get("current_recovery_state") or {}
    if state.get("is_stale"):
        return None
    return state.get("source_date") or None


@router.get("/dashboard-summary", dependencies=[Depends(require_ai_consents)])
async def dashboard_summary_analysis(
    day: Optional[str] = Query(None, description="YYYY-MM-DD"),
    athlete_id: str = Depends(get_current_athlete),
    tier: str = Depends(get_current_user_tier),
    model_name: str = Depends(get_current_gemini_analysis_model),
    db: Client = Depends(get_user_db),
):
    """
    Dashboard summary is on the critical render path, so we serve cached content
    immediately (even if the context fingerprint has drifted) and queue a
    background regeneration. Worst case the user sees yesterday's wording for
    one extra page load.
    """
    d, offset = await _resolve_day_and_offset(db, athlete_id, day)
    scope_key = d.isoformat()
    # Context reads and the cache read are independent once the day is known.
    ctx, cached = await gather_or_cancel(
        _load_dashboard_context(db, athlete_id, d, offset),
        _cached_dashboard_analysis(db, athlete_id, scope_key),
    )
    budget = _budget(athlete_id)
    fp = _analysis_fingerprint("dashboard_summary", ctx)

    flight_key = f"{athlete_id}:{scope_key}"
    # A free account never sees AI text cached while it had premium (e.g. a trial).
    if cached and not has_premium_access(tier) and cached.get("model") != "fallback":
        cached = None
    if cached and cached.get("content"):
        stale = cached.get("fingerprint") != fp or is_retryable_failed_analysis(cached.get("model"))
        if stale and has_premium_access(tier) and await _claim_regen(flight_key):
            async def _run_stale():
                try:
                    await run_llm_blocking(_compute_and_store, db, athlete_id, tier, "dashboard_summary", scope_key, ctx, model_name, budget)
                finally:
                    await _release_regen(flight_key)
            spawn_background(_run_stale())
        return {
            "status": "success",
            "analysis": {
                "content": _sanitize_analysis_content("dashboard_summary", ctx, cached["content"]),
                "fingerprint": cached.get("fingerprint"),
                "cached": True,
                "stale": stale,
                # Cached text written from an older context (stale) may quote another
                # row: its date is unknown, so the app treats it as such.
                "recovery_date": None if stale else _recovery_date(ctx),
            },
        }

    # No cached content yet. Return a fast fallback now and let the LLM warm the
    # cache for the next page load — never block the dashboard for ~2-5s on a
    # first-time Gemini call.
    if has_premium_access(tier) and await _claim_regen(flight_key):
        async def _run_cold():
            try:
                await run_llm_blocking(_compute_and_store, db, athlete_id, tier, "dashboard_summary", scope_key, ctx, model_name, budget)
            finally:
                await _release_regen(flight_key)
        spawn_background(_run_cold())

    fb = _fallback_content("dashboard_summary", ctx)
    return {
        "status": "success",
        "analysis": {
            "content": fb,
            "fingerprint": fp,
            "cached": False,
            "fallback": True,
            "recovery_date": _recovery_date(ctx),
        },
    }


def _first_present(row: Dict[str, Any], *keys: str) -> Any:
    """The first of ``keys`` whose value in ``row`` is not None (so a real 0 is kept)."""
    for key in keys:
        val = row.get(key)
        if val is not None:
            return val
    return None


# The workouts columns the context below reads (select("*") pulled the large
# raw_strava_payload / intervals / splits JSONB). avg_power_w, norm_power_w and
# elevation_gain_m are the real power / elevation columns: keep them here for the
# context's power and elevation fields. The other names it tries (workout_type,
# avg_power, notes, ...) are not columns, so they read None either way.
_WORKOUT_ANALYSIS_SELECT = (
    "sport,title,started_at,duration_seconds,tss,strain_score,avg_hr,max_hr,distance_m,"
    "avg_power_w,norm_power_w,elevation_gain_m"
)


@router.get("/workout/{workout_id}", dependencies=[Depends(require_ai_consents)])
async def workout_analysis(
    workout_id: UUID,
    athlete_id: str = Depends(get_current_athlete),
    tier: str = Depends(get_current_user_tier),
    model_name: str = Depends(get_current_gemini_analysis_model),
    db: Client = Depends(get_user_db),
):
    workout_id = str(workout_id)  # a non-UUID id is a 422, not a 500
    res = (
        await asyncio.to_thread(
            db.table("workouts")
            .select(_WORKOUT_ANALYSIS_SELECT)
            .eq("id", workout_id)
            .eq("athlete_id", athlete_id)
            .maybe_single()
            .execute
        )
    )
    row = res.data if res else None
    if not row:
        raise HTTPException(status_code=404, detail="Workout not found")

    # Build compact context: include only non-null fields.
    ctx: Dict[str, Any] = {"workout_id": workout_id}

    def _put(key: str, val: Any) -> None:
        if val is None:
            return
        if isinstance(val, str) and not val.strip():
            return
        ctx[key] = val

    _put("sport", row.get("sport") or row.get("workout_type"))
    _put("title", row.get("title"))
    _put("started_at", row.get("started_at") or row.get("start_time"))
    _put("duration_secs", row.get("duration_secs") or row.get("duration_seconds"))
    _put("tss", row.get("tss"))
    _put("strain_score", row.get("strain_score"))
    _put("avg_hr", row.get("avg_hr") or row.get("average_hr"))
    _put("max_hr", row.get("max_hr"))
    # The workouts columns are avg_power_w / norm_power_w / elevation_gain_m; the
    # older names stay as fallbacks. Elevation stays in meters like distance_meters.
    _put("avg_power", _first_present(row, "avg_power_w", "avg_power", "average_power"))
    _put("normalized_power", row.get("norm_power_w"))
    _put("max_power", row.get("max_power"))
    _put("distance_meters", row.get("distance_meters") or row.get("distance_m") or row.get("distance"))
    _put("elevation_gain_meters", _first_present(row, "elevation_gain_m", "elevation_gain_meters", "elevation_gain"))
    _put("notes", row.get("notes"))

    analysis = await run_llm_blocking(_get_or_compute, db, athlete_id, tier, "workout", workout_id, ctx, model_name=model_name, budget=_budget(athlete_id))
    return {"status": "success", "analysis": analysis}


@router.get("/time-in-zones", dependencies=[Depends(require_ai_consents)])
async def time_in_zones_analysis(
    window_start: Optional[str] = Query(None, description="YYYY-MM-DD"),
    window_end: Optional[str] = Query(None, description="YYYY-MM-DD"),
    sport: str = Query("all"),
    athlete_id: str = Depends(get_current_athlete),
    tier: str = Depends(get_current_user_tier),
    model_name: str = Depends(get_current_gemini_analysis_model),
    db: Client = Depends(get_user_db),
):
    end_d = await asyncio.to_thread(_parse_day, window_end, db, athlete_id)
    start_d = await asyncio.to_thread(_parse_day, window_start) if window_start else (end_d - timedelta(days=7))
    sport = (sport or "all").strip().lower()
    if sport not in _ZONE_SPORTS:
        raise HTTPException(status_code=422, detail="unknown sport")
    if start_d > end_d or (end_d - start_d).days > _MAX_ZONES_WINDOW_DAYS:
        raise HTTPException(status_code=422, detail="window is out of range")
    scope_key = f"{start_d.isoformat()}:{end_d.isoformat()}:{sport}"
    ctx = await asyncio.to_thread(_load_zones_context, db, athlete_id, start_d.isoformat(), end_d.isoformat(), sport)
    analysis = await run_llm_blocking(_get_or_compute, db, athlete_id, tier, "time_in_zones", scope_key, ctx, model_name=model_name, budget=_budget(athlete_id))
    return {"status": "success", "analysis": analysis}

