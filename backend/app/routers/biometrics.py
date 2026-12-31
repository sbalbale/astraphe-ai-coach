from fastapi import APIRouter, Depends, HTTPException, Query
from typing import Optional
import asyncio
import logging
from datetime import date, datetime, timedelta, timezone
import math
from uuid import UUID

from app.core.aio import gather_or_cancel
from app.core.cache_invalidation import invalidate_athlete_caches
from app.models.biometrics import ClientDailyBiometrics, DailyBiometrics
from app.services.processing import fetch_rows_newest_first, process_and_save_biometrics
from app.dependencies import action_rate_limit, get_current_athlete, get_user_db, run_supabase_call

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/biometrics", tags=["Biometrics"])


def _attach_running_zscores(rows: list[dict], field: str, z_field: str, span: int = 7) -> None:
    """
    Single-pass EWMA + EWMVar over `rows` (oldest -> newest), writing `z_field` on
    each row. The z-score on row i is computed against the EWMA *just before* i
    so today's value isn't allowed to influence its own baseline.
    """
    if not rows:
        return
    alpha = 2.0 / (float(span) + 1.0)
    ewma: Optional[float] = None
    ewmvar: float = 0.0
    seen = 0
    for row in rows:
        raw = row.get(field)
        try:
            v = float(raw) if raw is not None else None
        except Exception:  # expected: non-numeric value is skipped
            v = None
        if v is None or v == 0:
            row[z_field] = None
            continue

        if ewma is None or seen < 2:
            row[z_field] = 0.0 if seen == 0 else None
        else:
            sd = math.sqrt(max(ewmvar, 0.0))
            row[z_field] = 0.0 if sd <= 1e-9 else (v - ewma) / sd

        if ewma is None:
            ewma = v
            ewmvar = 0.0
        else:
            diff = v - ewma
            ewma = ewma + alpha * diff
            ewmvar = (1.0 - alpha) * (ewmvar + alpha * (diff ** 2))
        seen += 1

def _iso_utc(value) -> str:
    """Normalise a PostgREST timestamptz string (e.g. '...+00:00') to ISO UTC with 'Z'."""
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:  # expected: pass the raw value through
        return str(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


@router.get("")
async def get_biometrics(
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    limit: int = 60,
    before: Optional[date] = None,
    all: bool = False,
    athlete_id: str = Depends(get_current_athlete),
    db = Depends(get_user_db)
):
    """
    Returns daily biometric readings.

    Defaults to a paginated window for performance:
    - `limit` (default 60) days, ending at `before` (exclusive) or today.

    You can still request explicit ranges with `start_date`/`end_date`,
    or set `all=true` to return the full series (not recommended for very large histories).
    """
    safe_limit = max(1, min(int(limit or 60), 3650))
    # The default first page is fetched on every app start; cached in Redis (body_version).
    from app.core.body_cache import LIST_TTL, get_cached, set_cached

    cache_name = (
        f"biometrics:{safe_limit}"
        if not (start_date or end_date or before or all)
        else None
    )
    if cache_name:
        cached = await get_cached(athlete_id, cache_name)
        if cached is not None:
            return cached
    if not all and not end_date:
        # The athlete's local today, so east-of-UTC athletes see this morning's sleep.
        from app.services.time_utils import athlete_local_date

        today = await asyncio.to_thread(athlete_local_date, db, athlete_id)
    else:
        today = date.today()

    # Resolve range
    if all:
        resolved_start = start_date  # may be None (meaning: no lower bound)
        resolved_end = end_date      # may be None (meaning: no upper bound)
    elif start_date or end_date:
        resolved_start = start_date
        resolved_end = end_date or today
    else:
        # Default: most recent `limit` days
        resolved_end = (before - timedelta(days=1)) if before else today
        resolved_start = resolved_end - timedelta(days=safe_limit - 1)

    def bio_q():
        q = db.table("biometrics").select("*").eq("athlete_id", athlete_id)
        if resolved_start:
            q = q.gte("date", resolved_start.isoformat())
        if resolved_end:
            q = q.lte("date", resolved_end.isoformat())
        return q

    # Fetch individual sleep periods for the range
    def periods_q():
        q = db.table("sleep_periods").select("*").eq("athlete_id", athlete_id)
        if resolved_start:
            q = q.gte("date", resolved_start.isoformat())
        if resolved_end:
            q = q.lte("date", resolved_end.isoformat())
        return q

    # Sleep-stage timeline (hypnogram) segments, keyed by the same night date.
    # Paged, newest first: ~20 segments a night pass PostgREST's 1000-row cap within a 60-day
    # page, and a single oldest-first read dropped the *newest* nights' segments, so their
    # sleep-stage timeline disappeared once enough nights had stages.
    def seg_q():
        q = db.table("sleep_stage_segments").select("date, stage, start_at, end_at").eq("athlete_id", athlete_id)
        if resolved_start:
            q = q.gte("date", resolved_start.isoformat())
        if resolved_end:
            q = q.lte("date", resolved_end.isoformat())
        return q

    # The reads below are independent once the window is known, so they run concurrently.
    paged_window = not all and not (start_date or end_date)
    if paged_window:
        # If not explicitly asking for "all", cap the response size.
        # Desc + limit, then reverse to preserve oldest->newest order for charts.
        def bio_page():
            return bio_q().order("date", desc=True).limit(safe_limit).execute()

        # The window is `limit` calendar days and there's at most one row a day, so "more rows
        # than the limit" never happened and the app stopped paging at ~60 days. Look for the
        # newest row before the window instead, and page from just after it (a gap of empty
        # days then doesn't end paging with an empty page).
        def older_probe():
            return (
                db.table("biometrics")
                .select("date")
                .eq("athlete_id", athlete_id)
                .lt("date", resolved_start.isoformat())
                .order("date", desc=True)
                .limit(1)
                .execute()
            )

        bio_res, older_res, periods_rows, seg_rows = await gather_or_cancel(
            run_supabase_call(bio_page),
            run_supabase_call(older_probe),
            asyncio.to_thread(fetch_rows_newest_first, periods_q, "started_at"),
            asyncio.to_thread(fetch_rows_newest_first, seg_q, "start_at"),
        )
        bio_rows = bio_res.data or []
        bio_rows.reverse()
        older = (older_res.data if older_res else None) or []
        has_more = bool(older)
        next_before = (
            (date.fromisoformat(str(older[0]["date"])[:10]) + timedelta(days=1)).isoformat()
            if has_more
            else None
        )
    else:
        bio_rows, periods_rows, seg_rows = await gather_or_cancel(
            asyncio.to_thread(fetch_rows_newest_first, bio_q, "date"),
            asyncio.to_thread(fetch_rows_newest_first, periods_q, "started_at"),
            asyncio.to_thread(fetch_rows_newest_first, seg_q, "start_at"),
        )
        has_more = False
        next_before = None

    periods_by_date = {}
    for p in periods_rows:
        d = p["date"]
        if d not in periods_by_date:
            periods_by_date[d] = []
        periods_by_date[d].append(p)

    segments_by_date: dict = {}
    for s in seg_rows:
        segments_by_date.setdefault(s["date"], []).append(
            {"stage": s["stage"], "start_at": _iso_utc(s["start_at"]), "end_at": _iso_utc(s["end_at"])}
        )

    hrv_data = []
    sleep_data = []
    sleep_scores = []
    series = []

    # Attach per-row HRV/RHR z-scores (single pass, running EWMA span=7).
    # Each row's z is computed against the EWMA up to *but excluding* that row,
    # so today's reading can't inflate its own baseline.
    _attach_running_zscores(bio_rows, "hrv_rmssd", "hrv_z", span=7)
    _attach_running_zscores(bio_rows, "resting_hr", "rhr_z", span=7)

    for row in bio_rows:
        if row.get("hrv_rmssd"):
            hrv_data.append(row["hrv_rmssd"])
        
        # Sleep Duration
        if row.get("sleep_duration_min"):
            sleep_data.append(row["sleep_duration_min"] / 60.0)
        
        # Sleep Score
        s_score = row.get("sleep_score") or 0
        sleep_scores.append(s_score)
        
        # Attach individual periods to the daily row for easy consumption
        row["periods"] = periods_by_date.get(row["date"], [])
        row["stage_segments"] = segments_by_date.get(row["date"], [])
        series.append(row)

    result = {
        "hrvData": hrv_data,
        "sleepData": sleep_data,
        "sleepScores": sleep_scores,
        "series": series,
        "page": {
            "limit": safe_limit,
            "start_date": resolved_start.isoformat() if resolved_start else None,
            "end_date": resolved_end.isoformat() if resolved_end else None,
            "has_more": has_more,
            "next_before": next_before,
        },
    }
    if cache_name:
        # The window ends at the local today; the short TTL covers midnight.
        await set_cached(athlete_id, cache_name, result, LIST_TTL)
    return result

# Sleep fields of a biometrics row, cleared when one of the night's periods is deleted so the
# night is rebuilt from the periods that are left.
_SLEEP_FIELDS = (
    "sleep_duration_min", "sleep_in_bed_min", "sleep_score", "sleep_deep_pct", "sleep_rem_pct",
    "sleep_light_pct", "sleep_awake_pct", "sleep_bedtime", "sleep_wakeup",
)


def _manual_night_key(day: date) -> str:
    """One manual night per date: re-logging a night replaces it instead of adding a second."""
    return f"manual_{day.isoformat()}"


def _save_client_biometrics_sync(payload: DailyBiometrics, athlete_id: str, db) -> None:
    if payload.sleep_bedtime is not None and payload.sleep_wakeup is not None and not payload.is_nap:
        key = _manual_night_key(payload.date)
        payload.external_id = key
        # Earlier manual nights for this date (keyed by bedtime before) would be summed with
        # this one (22:00-06:30 then 23:00-06:30 came out ~16 h).
        (
            db.table("sleep_periods")
            .delete()
            .eq("athlete_id", athlete_id)
            .eq("date", payload.date.isoformat())
            .eq("source", "manual")
            .eq("is_nap", False)
            .neq("external_id", key)
            .execute()
        )
    else:
        payload.external_id = None  # a nap (or no session): keyed by its own start time
    process_and_save_biometrics(payload, athlete_id, db)


# Each write re-runs the day's scores and up to 14 following nights.
_biometrics_write_limit = action_rate_limit(
    "biometrics_write", 30, 60, "Too many sleep or body updates. Try again in a minute."
)


@router.post("/daily", dependencies=[Depends(_biometrics_write_limit)])
async def ingest_daily_biometrics(
    payload: ClientDailyBiometrics,
    athlete_id: str = Depends(get_current_athlete),
    db = Depends(get_user_db)
):
    """Save a daily biometric entry from the app (always source 'manual') and its recovery
    analysis before answering, so the app's refetch right after sees it and a failure is
    reported instead of lost."""
    payload.source = "manual"  # a client can't claim to be Garmin / WHOOP
    try:
        await asyncio.to_thread(_save_client_biometrics_sync, payload, athlete_id, db)
    except Exception:  # noqa: BLE001
        logger.exception("[biometrics] Failed to save daily biometrics date=%s", payload.date)
        raise HTTPException(status_code=500, detail="Failed to save biometrics")
    await invalidate_athlete_caches(athlete_id)
    return {"status": "success", "message": "Biometrics recorded", "date": payload.date}


def _delete_sleep_period_sync(period_id: str, athlete_id: str, db) -> Optional[str]:
    res = (
        db.table("sleep_periods")
        .select("id, date")
        .eq("id", period_id)
        .eq("athlete_id", athlete_id)
        .maybe_single()
        .execute()
    )
    # maybe_single() returns None (not a response with data=None) when no row matches.
    row = res.data if res else None
    if not row:
        return None
    day = str(row["date"])[:10]
    db.table("sleep_periods").delete().eq("id", period_id).eq("athlete_id", athlete_id).execute()
    # The stored night would otherwise win over the (now smaller or empty) set of periods.
    bio = (
        db.table("biometrics")
        .select("metric_sources")
        .eq("athlete_id", athlete_id)
        .eq("date", day)
        .maybe_single()
        .execute()
    )
    if bio and bio.data:
        sources = {k: v for k, v in (bio.data.get("metric_sources") or {}).items() if k not in _SLEEP_FIELDS}
        (
            db.table("biometrics")
            .update({**{f: None for f in _SLEEP_FIELDS}, "metric_sources": sources})
            .eq("athlete_id", athlete_id)
            .eq("date", day)
            .execute()
        )
    # Rebuild the day from the periods left (HRV, RHR and the rest stay as stored).
    process_and_save_biometrics(DailyBiometrics(date=day, source="manual"), athlete_id, db)
    return day


@router.delete("/sleep-periods/{period_id}", dependencies=[Depends(_biometrics_write_limit)])
async def delete_sleep_period(
    period_id: UUID,
    athlete_id: str = Depends(get_current_athlete),
    db = Depends(get_user_db),
):
    """Delete one of the athlete's sleep periods (a night or a nap) and rebuild that day."""
    try:
        day = await asyncio.to_thread(_delete_sleep_period_sync, str(period_id), athlete_id, db)
    except Exception:  # noqa: BLE001
        logger.exception(
            "[biometrics] Failed to delete sleep period %s", period_id, extra={"period_id": str(period_id)}
        )
        raise HTTPException(status_code=500, detail="Failed to delete sleep period")
    if day is None:
        raise HTTPException(status_code=404, detail="Sleep period not found")
    await invalidate_athlete_caches(athlete_id)
    return {"status": "success", "deleted_id": str(period_id), "date": day}

# Tables holding one athlete-local day of health data, keyed (athlete_id, date).
_DAY_TABLES = ("biometrics", "sleep_periods", "sleep_stage_segments", "heart_rate_series")


def _delete_day_sync(day: str, athlete_id: str, db) -> dict[str, int]:
    out: dict[str, int] = {}
    for table in _DAY_TABLES:
        res = db.table(table).delete().eq("athlete_id", athlete_id).eq("date", day).execute()
        out[table] = len(getattr(res, "data", None) or [])
    return out


@router.delete("/day/{day}", dependencies=[Depends(_biometrics_write_limit)])
async def delete_biometrics_day(
    day: date,
    athlete_id: str = Depends(get_current_athlete),
    db = Depends(get_user_db),
):
    """
    Delete one day of the athlete's daily health data: the daily biometrics row (HRV,
    resting HR, sleep, recovery and the rest), that day's sleep periods and stage
    segments, and its all-day heart-rate series. Workouts and weigh-ins have their own
    delete. Not consent-gated: deleting your own data is always allowed. A connected
    provider that still holds the day may send it again on a later sync or backfill.
    """
    try:
        deleted = await asyncio.to_thread(_delete_day_sync, day.isoformat(), athlete_id, db)
    except Exception:  # noqa: BLE001
        logger.exception("[biometrics] Failed to delete day %s", day)
        # Some tables may already be cleared: drop the caches so nothing shows stale values.
        await invalidate_athlete_caches(athlete_id)
        raise HTTPException(status_code=500, detail="Couldn't delete all of that day. Try again.")
    if not any(deleted.values()):
        raise HTTPException(status_code=404, detail="No data for that day")
    await invalidate_athlete_caches(athlete_id)
    return {"status": "success", "date": day.isoformat(), "deleted": deleted}


@router.get("/heart-rate")
async def get_heart_rate_day(
    day: Optional[date] = Query(None, alias="date"),
    athlete_id: str = Depends(get_current_athlete),
    db = Depends(get_user_db),
):
    """
    One local day of all-day heart rate (Garmin: 2-minute averages) with the day's
    workouts (recorded, or detected from this series: ``detected``), sleep, and the
    last 30 days of resting HR. ``date`` defaults to the athlete's local today.
    ``samples`` is empty when the day has no series.
    """
    from app.core.body_cache import HR_PAST_DAY_TTL, HR_TODAY_TTL, get_cached, set_cached
    from app.services.heart_rate_series import build_heart_rate_day
    from app.services.time_utils import athlete_local_date

    today = await asyncio.to_thread(athlete_local_date, db, athlete_id)
    day = day or today
    name = f"hrday:{day.isoformat()}"
    cached = await get_cached(athlete_id, name)
    if cached is not None:
        return cached
    payload = await asyncio.to_thread(build_heart_rate_day, db, athlete_id, day)
    await set_cached(athlete_id, name, payload, HR_TODAY_TTL if day >= today else HR_PAST_DAY_TTL)
    return payload
