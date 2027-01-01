import asyncio
import logging
import threading
import time
import uuid
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta, datetime, timezone
from types import SimpleNamespace
from typing import Any, Iterator

import numpy as np
from app.core.perf_log import perf_span
from app.services.background import spawn as spawn_background
from app.models.workout import WorkoutPayload
from app.models.biometrics import DailyBiometrics

from app.services.algorithms import (
    compute_tss_power, 
    compute_hrss_from_zones,
    compute_trss_pace,
    compute_ctl,
    compute_atl,
    compute_sleep_score,
    compute_sleep_need,
    DEFAULT_BASELINE_SLEEP_MIN,
    MAX_DEBT_LEFT_MIN,
    SLEEP_DEBT_DECAY_RATE,
    workout_strain_fields,
    compute_recovery_score,
    compute_readiness_score,
    calculate_rhr_baseline,
    calculate_hrv_baseline,
    calculate_spo2_baseline,
    calculate_temp_baseline,
    compute_ewma_stats,
    calculate_weekly_tss_target,
    calculate_threshold_hr_est
)

logger = logging.getLogger(__name__)

# Strava / vendor aliases → ``workouts.sport`` CHECK values (run, bike, swim, strength, row, mobility, other).
# Keys are matched case-insensitively via ``_SPORT_CANONICAL_LOOKUP``; unknown inputs → ``other``.
SPORT_CANONICAL = {
    # Rowing
    "Rowing": "row",
    "VirtualRow": "row",
    "IndoorRow": "row",
    "rowing": "row",
    # Running
    "Run": "run",
    "TrailRun": "run",
    "VirtualRun": "run",
    "running": "run",
    # Cycling
    "Ride": "bike",
    "VirtualRide": "bike",
    "MountainBikeRide": "bike",
    "GravelRide": "bike",
    "EBikeRide": "bike",
    "EMountainBikeRide": "bike",
    "Velomobile": "bike",
    "Handcycle": "bike",
    "cycling": "bike",
    # Strength
    "WeightTraining": "strength",
    "Crossfit": "strength",
    "HighIntensityIntervalTraining": "strength",
    "functional_fitness": "strength",
    # Strava's generic "Workout" can be anything (a class, a sport session), not a lift.
    "Workout": "other",
    # Mobility
    "Yoga": "mobility",
    "Stretching": "mobility",
    "Pilates": "mobility",
    # Swim
    "Swim": "swim",
    "OpenWaterSwim": "swim",
    "VirtualSwim": "swim",
    "PoolSwim": "swim",
    "LapSwim": "swim",
    "SwimInterval": "swim",
    "SwimWorkout": "swim",
    "SwimSet": "swim",
    "SwimLaps": "swim",
    "swimming": "swim",
    # Collapse to other (no ski / paddle / skate sport in workouts.sport)
    "Walk": "other",
    "Hike": "other",
    "NordicSki": "other",
    "BackcountrySki": "other",
    "AlpineSki": "other",
    "RollerSki": "other",
    "Snowshoe": "other",
    "Elliptical": "other",
    "StairStepper": "other",
    "Kayaking": "other",
    "Canoeing": "other",
    "StandUpPaddling": "other",
    "InlineSkate": "other",
    "IceSkate": "other",
    # Pass-through for values already stored / sent as DB enum
    "run": "run",
    "bike": "bike",
    "swim": "swim",
    "strength": "strength",
    "row": "row",
    "mobility": "mobility",
    "other": "other",
}

_SPORT_CANONICAL_LOOKUP: dict[str, str] = {k.lower(): v for k, v in SPORT_CANONICAL.items()}

# hr_detected (sessions found in all-day heart rate, see hr_activity_detection) is last:
# built from 2-minute averages, it yields to anything actually recorded, even manual.
# file_import (FIT / GPX files and Garmin data exports, services/history_import.py) ranks
# below every connected provider and below manual entries, so an import never overwrites a
# synced or hand-logged workout it merges into.
SOURCE_PRIORITY = [
    "garmin", "whoop", "intervals_icu", "strava", "healthkit", "manual", "file_import", "hr_detected",
]
HR_DETECTED_SOURCE = "hr_detected"

_DB_SPORTS = frozenset({"run", "bike", "swim", "strength", "row", "mobility", "other"})


def normalize_sport(raw_sport: str) -> str:
    """Map any vendor sport string to a ``workouts.sport`` value; unknown → ``other``."""
    if not raw_sport:
        return "other"
    return _SPORT_CANONICAL_LOOKUP.get(raw_sport.strip().lower(), "other")


def _sport_for_db(sport: str) -> str:
    """
    Ensure a value is safe for ``workouts.sport``. ``normalize_sport`` already returns DB
    enums; this still maps legacy intermediate names if any caller passes them.
    """
    c = (sport or "").strip().lower()
    if c in _DB_SPORTS:
        return c
    legacy = {"rowing": "row", "cycling": "bike", "walk": "other", "hike": "other"}
    return legacy.get(c, "other")


def _merge_strava_source_ids(existing_source_ids: dict[str, Any], strava_activity_id: int) -> None:
    """Accumulate every Strava activity id that maps to this canonical workout (multi-device duplicates)."""
    sid = str(int(strava_activity_id))
    raw = existing_source_ids.get("strava")
    if raw is None:
        existing_source_ids["strava"] = [sid]
        return
    if isinstance(raw, str):
        lst = [raw]
        if sid not in lst:
            lst.append(sid)
        existing_source_ids["strava"] = lst
        return
    if isinstance(raw, list):
        lst = [str(x) for x in raw]
        if sid not in lst:
            lst.append(sid)
        existing_source_ids["strava"] = lst
        return
    existing_source_ids["strava"] = [sid]


def _strip_none_update_values(d: dict[str, Any]) -> dict[str, Any]:
    """
    PostgREST PATCH semantics: omit keys whose value is None so we do not wipe existing DB fields.

    Use ``v is not None`` only — never truthiness (``if v``), or valid numeric zeros are dropped
    (e.g. ``tss=0``, ``strain_score=0`` on rest days or very short sessions).
    """
    return {k: v for k, v in d.items() if v is not None}

_QUALITY_FIELD_SOURCES: dict[str, tuple[str, ...]] = {
    field: tuple(SOURCE_PRIORITY)
    for field in (
        # Sport too: a lower-ranked source re-syncing a merged workout (WHOOP's "Activity")
        # no longer re-labels it on every sync.
        "sport",
        "title",
        "started_at",
        "ended_at",
        "duration_seconds",
        "distance_m",
        "elevation_gain_m",
        "calories",
        "avg_power_w",
        "norm_power_w",
        "avg_pace_sec_km",
        "tss",
        "avg_hr",
        "max_hr",
        "hr_zone_1_pct",
        "hr_zone_2_pct",
        "hr_zone_3_pct",
        "hr_zone_4_pct",
        "hr_zone_5_pct",
        "strain_score",
    )
}


def _source_quality_rank(field: str, source: str | None) -> int:
    order = _QUALITY_FIELD_SOURCES.get(field, tuple(SOURCE_PRIORITY))
    try:
        return order.index(source or "manual")
    except ValueError:  # expected: unranked source sorts last
        return len(order)


_FILL_ZERO_FIELDS = ("tss", "strain_score")


def _has_existing_metric_value(value: Any) -> bool:
    if value is None:
        return False
    if value == "":
        return False
    return True


def _quality_filter_workout_update(
    existing_row: dict[str, Any],
    incoming_source: str,
    update_data: dict[str, Any],
    recompute: bool = False,
) -> dict[str, Any]:
    current_source = existing_row.get("primary_source") or existing_row.get("source") or "manual"
    filtered: dict[str, Any] = {}
    for field, value in update_data.items():
        if value is None:
            continue
        if field not in _QUALITY_FIELD_SOURCES:
            filtered[field] = value
            continue
        existing = existing_row.get(field)
        # A stored 0 TSS / strain means "couldn't compute it then" (e.g. a zone-less first
        # sync), not a measurement: any source that can compute it may fill it. Otherwise a
        # lower-ranked source's real value was dropped and 12 workouts stayed at TSS 0.
        if field in _FILL_ZERO_FIELDS and (recompute or not existing):
            filtered[field] = value
            continue
        if not _has_existing_metric_value(existing):
            filtered[field] = value
            continue
        if _source_quality_rank(field, incoming_source) <= _source_quality_rank(field, current_source):
            filtered[field] = value
    return filtered


def _drop_user_edited_fields(existing_row: dict[str, Any], update_data: dict[str, Any]) -> dict[str, Any]:
    """
    A provider re-sync never undoes the athlete's own edits: the columns listed in the row's
    ``user_edited_fields`` (set by PATCH /v1/workouts/{id}) are left as the athlete saved them.
    RPE has its own rule (rpe_source) and isn't listed there.
    """
    edited = existing_row.get("user_edited_fields") or []
    if not edited:
        return update_data
    locked = set(edited)
    return {k: v for k, v in update_data.items() if k not in locked}

_BIOMETRIC_FIELD_SOURCES: dict[str, tuple[str, ...]] = {
    "hrv_rmssd": ("garmin", "whoop", "intervals_icu", "healthkit", "manual"),
    "resting_hr": ("garmin", "whoop", "intervals_icu", "healthkit", "manual"),
    "skin_temp": ("garmin", "whoop", "intervals_icu", "healthkit", "manual"),
    "spo2_pct": ("garmin", "whoop", "intervals_icu", "healthkit", "manual"),
    # Deviation-from-personal-baseline. Garmin reports this natively; other
    # sources' absolute skin_temp gets normalized into the same signal in
    # process_and_save_biometrics before this priority table ever sees it.
    "skin_temp_deviation_c": ("garmin", "whoop", "intervals_icu", "healthkit", "manual"),
    "sleep_duration_min": ("garmin", "whoop", "intervals_icu", "healthkit", "manual"),
    "sleep_in_bed_min": ("garmin", "whoop", "intervals_icu", "healthkit", "manual"),
    "sleep_deep_pct": ("garmin", "whoop", "intervals_icu", "healthkit", "manual"),
    "sleep_rem_pct": ("garmin", "whoop", "intervals_icu", "healthkit", "manual"),
    "sleep_light_pct": ("garmin", "whoop", "intervals_icu", "healthkit", "manual"),
    "sleep_awake_pct": ("garmin", "whoop", "intervals_icu", "healthkit", "manual"),
    "sleep_bedtime": ("garmin", "whoop", "intervals_icu", "healthkit", "manual"),
    "sleep_wakeup": ("garmin", "whoop", "intervals_icu", "healthkit", "manual"),
    "weight_kg": ("manual", "garmin", "whoop", "healthkit", "intervals_icu"),
    "height_cm": ("manual", "garmin", "whoop", "healthkit", "intervals_icu"),
}


def _biometric_source_quality_rank(field: str, source: str | None) -> int:
    order = _BIOMETRIC_FIELD_SOURCES.get(field, ("manual",))
    try:
        return order.index(source or "manual")
    except ValueError:  # expected: unranked source sorts last
        return len(order)


def _choose_biometric_metric(
    existing: dict[str, Any],
    metric_sources: dict[str, Any],
    field: str,
    incoming_value: Any,
    incoming_source: str,
) -> tuple[Any, str | None]:
    existing_value = existing.get(field)
    existing_source = metric_sources.get(field) or existing.get("hrv_source")
    if not _has_existing_metric_value(existing_value):
        return incoming_value, incoming_source if _has_existing_metric_value(incoming_value) else None
    if not _has_existing_metric_value(incoming_value):
        return existing_value, str(existing_source) if existing_source else None
    if _biometric_source_quality_rank(field, incoming_source) <= _biometric_source_quality_rank(
        field, str(existing_source) if existing_source else None
    ):
        return incoming_value, incoming_source
    return existing_value, str(existing_source) if existing_source else None


# Days of HRV / resting HR history before today's reading is scored against them (until
# then recovery treats the day as average: z = 0).
MIN_BASELINE_READINGS = 4
# How many following nights a changed day's strain / sleep debt is carried into.
SLEEP_FORWARD_MAX_DAYS = 14


def _awake_share(value: Any) -> float:
    """Awake as a percentage of time in bed, held to 0-100.

    Garmin used to store awake as a share of time *asleep*, which passed 100% on a broken
    night (121%) and made time asleep = in bed x (1 - awake%) negative.
    """
    try:
        pct = float(value)
    except (TypeError, ValueError):  # expected: missing awake % -> 0
        return 0.0
    if pct != pct:  # NaN
        return 0.0
    return min(100.0, max(0.0, pct))


def _periods_from_best_source(periods: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    One source per kind of sleep, so two wearables aren't added together: the
    highest-priority source (per _BIOMETRIC_FIELD_SOURCES["sleep_duration_min"]) that
    has a *main* sleep for the night, plus the highest-priority source that has naps.
    Choosing across both kinds at once let a source holding only a 30-minute nap
    (e.g. a Garmin not worn overnight) win and drop another source's full night.
    """

    def _best(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        by_source: dict[str, list[dict[str, Any]]] = {}
        for p in rows:
            by_source.setdefault(str(p.get("source") or "manual"), []).append(p)
        if len(by_source) <= 1:
            return rows
        best = min(by_source, key=lambda src: _biometric_source_quality_rank("sleep_duration_min", src))
        return by_source[best]

    rows = list(periods or [])
    mains = [p for p in rows if not p.get("is_nap")]
    naps = [p for p in rows if p.get("is_nap")]
    return _best(mains) + _best(naps)


def _set_metric_source(metric_sources: dict[str, Any], field: str, source: str | None, value: Any) -> None:
    if _has_existing_metric_value(value) and source:
        metric_sources[field] = source
    else:
        metric_sources.pop(field, None)

def write_body_metrics(
    db: Any,
    athlete_id: str,
    day: date,
    source: str,
    *,
    weight_kg: float | None = None,
    height_cm: float | None = None,
) -> list[str]:
    """
    Write weight/height for one day without overriding a higher-priority source
    (manual entries outrank every device, see _BIOMETRIC_FIELD_SOURCES). Returns the
    fields written. Provider body syncs used to upsert weight_kg directly, so a WHOOP
    sync overwrote the weight the athlete had just typed in.
    """
    res = (
        db.table("biometrics")
        .select("weight_kg, height_cm, metric_sources")
        .eq("athlete_id", athlete_id)
        .eq("date", day.isoformat())
        .limit(1)
        .execute()
    )
    existing = ((res.data if res else None) or [{}])[0] or {}
    sources = dict(existing.get("metric_sources") or {})
    update: dict[str, Any] = {}
    for field, value in (("weight_kg", weight_kg), ("height_cm", height_cm)):
        if value is None:
            continue
        current_src = sources.get(field)
        if (
            existing.get(field) is not None
            and current_src
            and _biometric_source_quality_rank(field, source) > _biometric_source_quality_rank(field, current_src)
        ):
            continue
        update[field] = round(float(value), 2 if field == "weight_kg" else 1)
        sources[field] = source
    if update:
        _upsert_biometrics_sync(
            db, {"athlete_id": athlete_id, "date": day.isoformat(), **update, "metric_sources": sources}
        )
    return list(update)


_MERGE_BIOMETRICS_RPC = "merge_biometrics_day"


def _json_ready(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _merge_biometrics_rpc_sync(db: Any, payload: dict[str, Any]) -> bool:
    """Write the day through ``merge_biometrics_day`` (migration 20270101200100): one
    statement that keeps every stored value whose key the payload leaves out, clears the
    columns the payload sets to an explicit null, and merges metric_sources (minus the
    cleared columns), so two writers on different replicas that each read the day before
    the other wrote can't wipe each other's fields. False when the function isn't
    available (not migrated yet, or a test double), and the caller upserts instead."""
    rpc = getattr(db, "rpc", None)
    if rpc is None:
        return False
    try:
        res = rpc(_MERGE_BIOMETRICS_RPC, {"p_row": {k: _json_ready(v) for k, v in payload.items()}}).execute()
    except Exception as exc:
        msg = str(exc)
        if "PGRST202" in msg or (_MERGE_BIOMETRICS_RPC in msg and ("not find" in msg or "does not exist" in msg)):
            return False
        if "42501" in msg or "permission denied" in msg:
            # A client that may not call it: the plain upsert (same RLS) decides.
            logger.warning("[biometrics] merge_biometrics_day not permitted; plain upsert")
            return False
        raise
    # The function returns true; anything else (a stub) didn't write.
    return getattr(res, "data", None) is True


def _upsert_biometrics_sync(db: Any, payload: dict[str, Any], *, clears: bool = False) -> None:
    """Write part of a day's biometrics row (field-level merge).

    Partial writers (the default: a weigh-in, body metrics, the day strain) write only the
    fields they have: None values are dropped, so a stored value is never cleared by a
    writer that doesn't own it. ``clears=True`` is for the full recompute
    (_process_and_save_biometrics): its None values are explicit nulls that clear the
    column and its metric_sources entry."""
    if not clears:
        payload = {k: v for k, v in payload.items() if v is not None}
    if _merge_biometrics_rpc_sync(db, payload):
        return
    try:
        db.table("biometrics").upsert(payload, on_conflict="athlete_id,date").execute()
        return
    except Exception as exc:
        msg = str(exc)
        if "metric_sources" not in msg and "schema cache" not in msg:
            raise
        logger.warning(
            "[biometrics] upsert rejected metric_sources (schema cache?); retrying without it: %s", msg
        )
    fallback = dict(payload)
    fallback.pop("metric_sources", None)
    db.table("biometrics").upsert(fallback, on_conflict="athlete_id,date").execute()





def _parse_workout_dt(val: Any) -> datetime | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val
    if isinstance(val, str):
        try:
            s = val
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            return datetime.fromisoformat(s)
        except ValueError:  # expected: unparseable timestamp -> None
            return None
    return None


def _workout_duration_seconds_from_row(row: dict) -> int:
    """Match GET /v1/workouts duration resolution (explicit fields, then ended - started)."""
    for k in ("duration_seconds", "duration_secs"):
        if row.get(k) is not None:
            try:
                val = int(row[k])
                if val >= 0:
                    return val
            except (TypeError, ValueError):  # expected: try the next field
                pass
    start = _parse_workout_dt(row.get("started_at"))
    end = _parse_workout_dt(row.get("ended_at"))
    if start and end:
        if start.tzinfo is None and end.tzinfo is not None:
            start = start.replace(tzinfo=timezone.utc)
        if end.tzinfo is None and start.tzinfo is not None:
            end = end.replace(tzinfo=timezone.utc)
        return max(0, int((end - start).total_seconds()))
    return 0


def _compute_daily_strain_from_workout_rows(rows: list[dict]) -> int:
    """Strain from workouts alone (no all-day heart rate); see app.services.day_strain."""
    from app.services.day_strain import workouts_strain_parts

    return workouts_strain_parts(rows)["strain"]


# Workout columns day strain needs (zones for the heart-rate load; sport, duration and RPE
# for the neuromuscular load).
DAY_STRAIN_WORKOUT_COLUMNS = (
    "hr_zone_1_pct,hr_zone_2_pct,hr_zone_3_pct,hr_zone_4_pct,hr_zone_5_pct,"
    "duration_seconds,started_at,ended_at,sport,rpe,source,duplicate_of"
)

def _compute_sleep_score_without_architecture(actual_sleep_min: float, sleep_need_min: float, awake_min: float = 0.0) -> int:
    """Backup sleep score when a provider gives duration but no REM/deep/light stages."""
    if sleep_need_min <= 0 or actual_sleep_min <= 0:
        return 0

    need = float(sleep_need_min)
    slept = float(actual_sleep_min)
    ratio = slept / need
    if ratio <= 0.50:
        base = 45.0 * (ratio / 0.50)
    elif ratio <= 0.75:
        base = 45.0 + (25.0 * ((ratio - 0.50) / 0.25))
    else:
        base = 70.0 + (30.0 * min(1.0, (ratio - 0.75) / 0.25))

    return int(round(np.clip(base - (float(awake_min) * 0.3), 0, 100)))



def _local_day_window_utc(day: date, offset_min: int) -> tuple[str, str]:
    """UTC ISO bounds [start, end) of the athlete's local calendar day."""
    tz = timezone(timedelta(minutes=offset_min or 0))
    start = datetime(day.year, day.month, day.day, tzinfo=tz).astimezone(timezone.utc)
    return start.isoformat(), (start + timedelta(days=1)).isoformat()


def _local_day_of(instant: datetime, offset_min: int) -> date:
    """The athlete's local calendar day of a timestamp (naive timestamps are UTC)."""
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    return (instant.astimezone(timezone.utc) + timedelta(minutes=offset_min or 0)).date()


def _refresh_daily_strain_for_instant_sync(db: Any, athlete_id: str, instant: datetime) -> int:
    """Refresh strain for the local day a workout started on."""
    from app.services.time_utils import fetch_athlete_timezone_offset_min

    offset = fetch_athlete_timezone_offset_min(db, athlete_id)
    return _refresh_daily_strain_for_day_sync(db, athlete_id, _local_day_of(instant, offset), offset_min=offset)


def _refresh_daily_strain_for_day_sync(
    db: Any,
    athlete_id: str,
    day: date,
    *,
    offset_min: int | None = None,
    propagate_forward: bool = True,
) -> int:
    """
    Recompute biometrics.strain_score for one of the athlete's *local* calendar days
    from stored workout zones. Returns strain 0-100. (It used the UTC day, so an
    evening workout west of UTC counted toward tomorrow, and biometrics rows are
    keyed by local date.)

    A day without a biometrics row (Strava-only athlete, watch not worn) gets one holding
    just the strain, which an update used to drop. When the strain changed, the following
    nights' sleep need / debt / score are brought up to date (they read this day's strain).
    """
    if offset_min is None:
        from app.services.time_utils import fetch_athlete_timezone_offset_min

        offset_min = fetch_athlete_timezone_offset_min(db, athlete_id)
    day_start, day_end = _local_day_window_utc(day, offset_min)
    res = (
        db.table("workouts")
        .select(DAY_STRAIN_WORKOUT_COLUMNS)
        .eq("athlete_id", athlete_id)
        .gte("started_at", day_start)
        .lt("started_at", day_end)
        .execute()
    )
    rows = counted_workouts((res.data if res else None) or [])  # pieces of another workout: no
    # Workouts plus all-day heart rate outside them (app.services.day_strain).
    from app.services.day_strain import compute_day_strain_parts

    parts = compute_day_strain_parts(db, athlete_id, day, rows)
    strain = parts["strain"]
    fields = {"strain_score": strain, "strain_load_cv": parts["cv"], "strain_load_nm": parts["nm"]}
    current_res = (
        db.table("biometrics").select("strain_score")
        .eq("athlete_id", athlete_id).eq("date", day.isoformat()).limit(1).execute()
    )
    current_rows = (current_res.data if current_res else None) or []
    current = current_rows[0] if current_rows else None
    if current is not None:
        db.table("biometrics").update(fields).eq("athlete_id", athlete_id).eq("date", day.isoformat()).execute()
    elif strain > 0:
        # Upsert sets only these columns on conflict (a row created meanwhile keeps the rest).
        _upsert_biometrics_sync(db, {"athlete_id": athlete_id, "date": day.isoformat(), **fields})
    if propagate_forward and (current or {}).get("strain_score") != strain and (current is not None or strain > 0):
        _propagate_sleep_forward_sync(db, athlete_id, day, offset_min)
    return strain


def _workout_dates_for_athlete(rows: list[dict], offset_min: int = 0) -> list[date]:
    """Local calendar days that have a workout."""
    dates: set[date] = set()
    for row in rows:
        started = _parse_workout_dt(row.get("started_at"))
        if started is not None:
            dates.add(_local_day_of(started, offset_min))
    return sorted(dates)


# PostgREST returns at most this many rows per request (supabase/config.toml max_rows).
_PAGE_SIZE = 1000


def _fetch_all_rows(build_query: Any, page_size: int = _PAGE_SIZE) -> list[dict[str, Any]]:
    """
    Read every row of an (ordered) query, a page at a time. Without paging, PostgREST
    silently caps a select at max_rows, so an athlete with more than 1000 workouts lost
    their newest ones from CTL/ATL. ``build_query`` returns a fresh query builder.
    """
    rows: list[dict[str, Any]] = []
    start = 0
    while True:
        res = build_query().range(start, start + page_size - 1).execute()
        batch = (res.data if res else None) or []
        rows.extend(batch)
        if len(batch) < page_size:
            return rows
        start += page_size


def fetch_rows_newest_first(build_query: Any, column: str, page_size: int = _PAGE_SIZE) -> list[dict[str, Any]]:
    """
    Every row of ``build_query()`` (an unordered query), returned oldest to newest by ``column``.
    Pages are read newest first, so if a read is ever cut short it is the oldest rows that go
    missing, never the most recent ones.
    """
    rows = _fetch_all_rows(lambda: build_query().order(column, desc=True), page_size)
    rows.sort(key=lambda r: str(r.get(column) or ""))
    return rows


_STRAIN_FIELDS = ("strain_score", "strain_load_cv", "strain_load_nm")


def _strain_fields_equal(current: dict[str, Any], fields: dict[str, Any]) -> bool:
    for k in _STRAIN_FIELDS:
        old, new = current.get(k), fields.get(k)
        if old is None or new is None:
            if old is not new:
                return False
        elif float(old) != float(new):
            return False
    return True


def refresh_all_daily_strain_sync(db: Any, athlete_id: str, *, propagate_forward: bool = True) -> dict[str, int]:
    """
    Fast path: refresh biometrics.strain_score for every day that has a workout or an
    all-day heart rate series (day strain counts the series too, so rest days change).

    Same result as ``_refresh_daily_strain_for_day_sync`` on each day, but read and written
    in bulk (it was ~5 queries a day, thousands for a long history): all workouts are read
    once (paged), the athlete row once, and then a month at a time the month's biometrics
    strain columns (one query), its series (a query per week: whole-day sample arrays) and
    one upsert of the changed days that sets only the strain columns. A month's series are
    dropped before the next is read, and each month is written right after it's computed.
    As before, a day without a biometrics row gets one only when its strain is > 0.

    No day propagates on its own; afterwards one walk from the first day refreshed re-runs
    only the nights whose sleep need went stale. (A full reprocess passes
    propagate_forward=False: its biometrics pass already ran in order.)
    """
    from app.core.perf_log import perf_span
    from app.services.day_strain import compute_day_strain_parts
    from app.services.heart_rate_series import load_series_for_days
    from app.services.time_utils import fetch_athlete_timezone_offset_min

    with perf_span("refresh_all_daily_strain", athlete_id=athlete_id) as span:
        rows = _fetch_all_rows(
            lambda: db.table("workouts").select(DAY_STRAIN_WORKOUT_COLUMNS)
            .eq("athlete_id", athlete_id).order("started_at").order("id")
        )
        offset = fetch_athlete_timezone_offset_min(db, athlete_id)
        series_rows = _fetch_all_rows(
            lambda: db.table("heart_rate_series").select("date")
            .eq("athlete_id", athlete_id).order("date").order("source")
        )
        series_day_set = {date.fromisoformat(str(r["date"])[:10]) for r in series_rows if r.get("date")}

        workouts_by_day: dict[date, list[dict[str, Any]]] = {}
        for row in rows:
            started = _parse_workout_dt(row.get("started_at"))
            if started is not None:
                workouts_by_day.setdefault(_local_day_of(started, offset), []).append(row)
        days = sorted(set(workouts_by_day) | series_day_set)
        span["days"] = len(days)
        if not days:
            return {"days": 0}

        months: dict[tuple[int, int], list[date]] = {}
        for d in days:
            months.setdefault((d.year, d.month), []).append(d)

        athlete: dict[str, Any] | None = None
        written = 0
        for month_days in months.values():
            res = (
                db.table("biometrics").select("date," + ",".join(_STRAIN_FIELDS))
                .eq("athlete_id", athlete_id)
                .gte("date", month_days[0].isoformat()).lte("date", month_days[-1].isoformat()).execute()
            )
            current_by_day = {
                str(r["date"])[:10]: r for r in ((res.data if res else None) or []) if isinstance(r, dict) and r.get("date")
            }
            series_by_day = load_series_for_days(db, athlete_id, [d for d in month_days if d in series_day_set])
            payloads: list[dict[str, Any]] = []
            for d in month_days:
                series = series_by_day.get(d)
                if athlete is None and series is not None and series.samples:
                    res = db.table("athletes").select("*").eq("id", athlete_id).maybe_single().execute()
                    athlete = (res.data if res else None) or {}
                day_rows = counted_workouts(workouts_by_day.get(d, []))  # pieces of another workout: no
                parts = compute_day_strain_parts(db, athlete_id, d, day_rows, series=series, athlete=athlete)
                fields = {"strain_score": parts["strain"], "strain_load_cv": parts["cv"], "strain_load_nm": parts["nm"]}
                current = current_by_day.get(d.isoformat())
                if current is not None:
                    if _strain_fields_equal(current, fields):
                        continue  # already stored: the update would write the same values
                elif not parts["strain"] > 0:
                    continue  # no row and nothing to record
                # Upsert sets only these columns on conflict (the row's other columns stay).
                payloads.append({"athlete_id": athlete_id, "date": d.isoformat(), **fields})
            if payloads:
                db.table("biometrics").upsert(payloads, on_conflict="athlete_id,date").execute()
                written += len(payloads)
        span["written"] = written

    if propagate_forward:
        _propagate_sleep_forward_sync(db, athlete_id, days[0], offset, through=days[-1])
    return {"days": len(days)}


def _find_or_create_canonical_workout_sync(
    db: Any,
    athlete_id: str,
    source: str,
    sport_type: str,
    started_at: datetime,
    elapsed_time_seconds: int,
    external_id: str | None = None,
    strava_activity_id: int | None = None,
    strava_activity_payload: dict | None = None,
    garmin_activity_id: int | None = None,
    distance_m: float | None = None,
) -> tuple[dict, bool]:
    """
    Find an existing canonical workout that matches this session, or create a new one.
    ``sport_type`` must be a DB sport from ``normalize_sport``; ``_sport_for_db`` normalizes inserts.

    Match criteria:
      1. Exact: strava_activity_id matches (Strava fast path)
      2. Exact: garmin_activity_id matches (Garmin fast path)
      3. Exact: this source's external_id (as the row's own id, or merged into source_ids)
      4. Fuzzy: same sport + started_at within ±60 s + distance within 5%, whatever the
         durations (one provider's elapsed time vs another's timer time on a paused ride)
      5. Fuzzy: same athlete + sport + started_at within ±10min + duration within 20%
      6. Fuzzy, any sport: started_at within ±3min + duration within 10% from another
         source (providers classify the same session differently, e.g. WHOOP "Activity")

    No match: the new row is created. When it lies >= 80% inside another source's workout,
    it's created with ``duplicate_of`` = that workout; when other sources' workouts lie
    >= 80% inside it, they get ``duplicate_of`` = the new row. TSS / strain sums skip rows
    with ``duplicate_of`` set (a WHOOP hour holding two Strava pieces counted all three).

    On merge: updates source_ids, elevates primary_source by SOURCE_PRIORITY order.
    Strava duplicates accumulate in ``source_ids["strava"]`` (list of ids). Primary
    Strava detail selection happens in ``app.services.strava`` after streams/laps
    are fetched, so this resolver only links candidate ids to the canonical row.

    On create: inserts a minimal row; caller should UPDATE full workout fields afterward.
    """
    DEDUP_WINDOW_SECONDS = 600
    DURATION_TOLERANCE = 0.20

    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=timezone.utc)

    db_sport = _sport_for_db(sport_type)
    dur_i = max(0, int(elapsed_time_seconds or 0))
    ended_at = started_at + timedelta(seconds=dur_i)
    if distance_m is None and isinstance(strava_activity_payload, dict):
        distance_m = strava_activity_payload.get("distance")

    if source != HR_DETECTED_SOURCE and dur_i > 0:
        # A recorded workout replaces any heart-rate detection it overlaps, so the
        # effort isn't counted twice (the detection's start/sport rarely fuzzy-match).
        # The lower bound on started_at keeps this an index range scan instead of a walk
        # over every earlier workout (no detection spans MAX_WORKOUT_SPAN).
        db.table("workouts").delete().eq("athlete_id", athlete_id).eq(
            "source", HR_DETECTED_SOURCE
        ).gte("started_at", (started_at - MAX_WORKOUT_SPAN).isoformat()).lt(
            "started_at", ended_at.isoformat()
        ).gt("ended_at", started_at.isoformat()).execute()

    def _merge_exact_hit(row: dict[str, Any]) -> tuple[dict, bool]:
        existing_source_ids = dict(row.get("source_ids") or {})
        if external_id and source != "strava":
            existing_source_ids[source] = external_id
        if strava_activity_id is not None:
            _merge_strava_source_ids(existing_source_ids, strava_activity_id)
        if row.get("source") == "whoop" and row.get("external_id"):
            existing_source_ids.setdefault("whoop", str(row["external_id"]))

        current_primary = row.get("primary_source") or "manual"
        new_primary = current_primary
        if current_primary in SOURCE_PRIORITY:
            if SOURCE_PRIORITY.index(source) < SOURCE_PRIORITY.index(current_primary):
                new_primary = source
        else:
            new_primary = source

        merge_update: dict[str, Any] = {
            "source_ids": existing_source_ids,
            "primary_source": new_primary,
        }
        if garmin_activity_id is not None and not row.get("garmin_activity_id"):
            merge_update["garmin_activity_id"] = garmin_activity_id
        if strava_activity_id is not None and not row.get("strava_activity_id"):
            merge_update["strava_activity_id"] = strava_activity_id
        merge_payload = _strip_none_update_values(merge_update)
        if merge_payload:
            updated = db.table("workouts").update(merge_payload).eq("id", row["id"]).execute()
            merged_row = (updated.data or [row])[0]
            return (merged_row, False)
        return (row, False)

    if strava_activity_id is not None:
        exact = (
            db.table("workouts")
            .select("*")
            .eq("athlete_id", athlete_id)
            .eq("strava_activity_id", strava_activity_id)
            .maybe_single()
            .execute()
        )
        if exact and exact.data:
            return _merge_exact_hit(exact.data)

    if garmin_activity_id is not None:
        exact = (
            db.table("workouts")
            .select("*")
            .eq("athlete_id", athlete_id)
            .eq("garmin_activity_id", garmin_activity_id)
            .maybe_single()
            .execute()
        )
        if exact and exact.data:
            return _merge_exact_hit(exact.data)

    if external_id and source != "strava":
        # An edited/re-sent WHOOP, Intervals or manual workout must update its row, not
        # fall through to the fuzzy match (its new start/duration may no longer match)
        # and then hit the unique key on insert.
        ext = str(external_id)
        own = (
            db.table("workouts")
            .select("*")
            .eq("athlete_id", athlete_id)
            .eq("source", source)
            .eq("external_id", ext)
            .limit(1)
            .execute()
        )
        hit = ((own.data if own else None) or [None])[0]
        if hit is None:
            # Served by the partial expression index workouts_source_ids_<source>
            # (20261226120000_perf_indexes.sql). ->> compares as text, so ids stored as
            # JSON numbers by older code still match (a jsonb @> containment would not).
            merged = (
                db.table("workouts")
                .select("*")
                .eq("athlete_id", athlete_id)
                .eq(f"source_ids->>{source}", ext)
                .limit(1)
                .execute()
            )
            hit = ((merged.data if merged else None) or [None])[0]
        if hit:
            return _merge_exact_hit(hit)

    def _is_other_session_from_same_source(row: dict[str, Any]) -> bool:
        """Same provider, different id: two distinct sessions, never merge."""
        if not external_id or source == "strava" or row.get("source") != source:
            return False
        row_ext = row.get("external_id")
        return bool(row_ext) and str(row_ext) != str(external_id)

    from_ts = started_at.timestamp() - DEDUP_WINDOW_SECONDS
    to_ts = started_at.timestamp() + DEDUP_WINDOW_SECONDS
    from_iso = datetime.fromtimestamp(from_ts, tz=timezone.utc).isoformat()
    to_iso = datetime.fromtimestamp(to_ts, tz=timezone.utc).isoformat()

    candidates = (
        db.table("workouts")
        .select("*")
        .eq("athlete_id", athlete_id)
        .eq("sport", db_sport)
        .gte("started_at", from_iso)
        .lte("started_at", to_iso)
        .execute()
    )
    rows = candidates.data or []

    matched = None
    # Same start (±60 s) and same distance (±5%): the same session, even when one provider
    # gives timer time and the other elapsed time (a paused ride was stored twice).
    for row in rows:
        if _is_other_session_from_same_source(row):
            continue
        row_start = _parse_workout_dt(row.get("started_at"))
        if row_start is None:
            continue
        if row_start.tzinfo is None:
            row_start = row_start.replace(tzinfo=timezone.utc)
        if abs((row_start - started_at).total_seconds()) <= SAME_START_SECONDS and _same_distance(
            row.get("distance_m"), distance_m
        ):
            matched = row
            break

    for row in rows if matched is None else []:
        if _is_other_session_from_same_source(row):
            continue
        existing_duration = row.get("duration_seconds") or 0
        if existing_duration > 0 and dur_i > 0:
            ratio = abs(existing_duration - dur_i) / max(existing_duration, dur_i)
            tol = DURATION_TOLERANCE
            # WHOOP vs Strava often disagree on elapsed vs moving time for the same session.
            if row.get("source") == "whoop" and source == "strava":
                tol = 0.35
            if ratio <= tol:
                matched = row
                break
        elif existing_duration == 0 or dur_i == 0:
            matched = row
            break

    if matched is None and dur_i > 0:
        CROSS_SPORT_WINDOW_SECONDS = 180
        CROSS_SPORT_TOLERANCE = 0.10
        near = (
            db.table("workouts")
            .select("*")
            .eq("athlete_id", athlete_id)
            .neq("source", source)
            .gte("started_at", datetime.fromtimestamp(started_at.timestamp() - CROSS_SPORT_WINDOW_SECONDS, tz=timezone.utc).isoformat())
            .lte("started_at", datetime.fromtimestamp(started_at.timestamp() + CROSS_SPORT_WINDOW_SECONDS, tz=timezone.utc).isoformat())
            .execute()
        )
        # Closest candidate wins (start and duration both count), not whichever row
        # the database returned first, so a misfire is reproducible and the better
        # of two near-simultaneous rows is chosen.
        best_score: float | None = None
        for row in (near.data if near else None) or []:
            existing_duration = row.get("duration_seconds") or 0
            if existing_duration <= 0:
                continue
            dur_ratio = abs(existing_duration - dur_i) / max(existing_duration, dur_i)
            if dur_ratio > CROSS_SPORT_TOLERANCE:
                continue
            row_start = _parse_workout_dt(row.get("started_at"))
            if row_start is None:
                continue
            if row_start.tzinfo is None:
                row_start = row_start.replace(tzinfo=timezone.utc)
            start_gap = abs((row_start - started_at).total_seconds())
            score = start_gap / CROSS_SPORT_WINDOW_SECONDS + dur_ratio / CROSS_SPORT_TOLERANCE
            if best_score is None or score < best_score:
                best_score, matched = score, row

    if matched:
        workout_id = matched["id"]
        existing_source_ids = dict(matched.get("source_ids") or {})
        if matched.get("source") == "whoop" and matched.get("external_id"):
            existing_source_ids.setdefault("whoop", str(matched["external_id"]))
        if external_id and source != "strava":
            existing_source_ids[source] = external_id
        if strava_activity_id is not None:
            _merge_strava_source_ids(existing_source_ids, strava_activity_id)
        current_primary = matched.get("primary_source") or "manual"
        new_primary = current_primary
        if current_primary in SOURCE_PRIORITY:
            if SOURCE_PRIORITY.index(source) < SOURCE_PRIORITY.index(current_primary):
                new_primary = source
        else:
            new_primary = source

        merge_update: dict[str, Any] = {
            "source_ids": existing_source_ids,
            "primary_source": new_primary,
        }
        if strava_activity_id is not None and not matched.get("strava_activity_id"):
            merge_update["strava_activity_id"] = strava_activity_id
        if garmin_activity_id is not None and not matched.get("garmin_activity_id"):
            merge_update["garmin_activity_id"] = garmin_activity_id

        merge_payload = _strip_none_update_values(merge_update)
        if merge_payload:
            updated = db.table("workouts").update(merge_payload).eq("id", workout_id).execute()
            merged_row = (updated.data or [matched])[0]
        else:
            merged_row = matched
        return (merged_row, False)

    init_source_ids: dict[str, Any] = {}
    if external_id and source != "strava":
        init_source_ids[source] = external_id
    if strava_activity_id is not None:
        _merge_strava_source_ids(init_source_ids, strava_activity_id)

    insert_row: dict[str, Any] = {
        "athlete_id": athlete_id,
        "source": source,
        "primary_source": source,
        "sport": db_sport,
        "started_at": started_at.isoformat(),
        "ended_at": ended_at.isoformat(),
        "duration_seconds": dur_i,
        "source_ids": init_source_ids,
    }
    if external_id is not None:
        insert_row["external_id"] = external_id
    if strava_activity_id is not None:
        insert_row["strava_activity_id"] = strava_activity_id
    if garmin_activity_id is not None:
        insert_row["garmin_activity_id"] = garmin_activity_id

    container, contained = (None, [])
    if source != HR_DETECTED_SOURCE and dur_i > 0:
        container, contained = _containment_overlaps(db, athlete_id, source, started_at, dur_i)
    if container is not None:
        insert_row["duplicate_of"] = container["id"]

    created = db.table("workouts").insert(insert_row).execute()
    new_row = (created.data or [{}])[0]
    if container is None and new_row.get("id"):
        for row in contained:
            db.table("workouts").update({"duplicate_of": new_row["id"]}).eq("id", row["id"]).execute()
    return (new_row, True)


# A workout lying this much inside another source's workout is a piece of the same session.
CONTAINED_SHARE = 0.80
# Same session regardless of duration: start within this many seconds, distance within 5%.
SAME_START_SECONDS = 60
SAME_DISTANCE_TOLERANCE = 0.05
# No single workout lasts longer than this: overlap queries bound started_at from below
# with it so they range-scan the (athlete_id, started_at) index instead of reading every
# earlier workout. Generous on purpose (multi-day ultras / expedition recordings) so it
# never changes which rows match; a week of workouts is still only a handful of rows.
MAX_WORKOUT_SPAN = timedelta(days=7)
# Columns _containment_overlaps reads from each row (and its callers use only "id").
_CONTAINMENT_COLUMNS = "id,source,duplicate_of,started_at,duration_seconds"


def _same_distance(a: Any, b: Any) -> bool:
    try:
        x, y = float(a or 0), float(b or 0)
    except (TypeError, ValueError):  # expected: non-numeric distance
        return False
    if x <= 0 or y <= 0:
        return False
    return abs(x - y) / max(x, y) <= SAME_DISTANCE_TOLERANCE


def _row_span(row: dict[str, Any]) -> tuple[datetime, datetime] | None:
    start = _parse_workout_dt(row.get("started_at"))
    dur = row.get("duration_seconds") or 0
    if start is None or dur <= 0:
        return None
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    return start, start + timedelta(seconds=int(dur))


def _containment_overlaps(
    db: Any, athlete_id: str, source: str, started_at: datetime, dur_s: int
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """
    Other sources' counted workouts overlapping a new one of ``dur_s`` seconds from
    ``started_at``: (the longest one holding >= 80% of it, or None; the ones it holds >= 80% of).
    Same-source rows are separate sessions and are never paired.
    """
    ended_at = started_at + timedelta(seconds=dur_s)
    res = (
        db.table("workouts")
        .select(_CONTAINMENT_COLUMNS)
        .eq("athlete_id", athlete_id)
        .neq("source", source)
        .gte("started_at", (started_at - MAX_WORKOUT_SPAN).isoformat())
        .lt("started_at", ended_at.isoformat())
        .gt("ended_at", started_at.isoformat())
        .execute()
    )
    container: dict[str, Any] | None = None
    container_dur = 0
    contained: list[dict[str, Any]] = []
    for row in (res.data if res else None) or []:
        if row.get("source") in (source, HR_DETECTED_SOURCE) or row.get("duplicate_of"):
            continue
        span = _row_span(row)
        if span is None:
            continue
        row_start, row_end = span
        overlap = (min(row_end, ended_at) - max(row_start, started_at)).total_seconds()
        if overlap <= 0:
            continue
        row_dur = (row_end - row_start).total_seconds()
        if row_dur >= dur_s and overlap >= CONTAINED_SHARE * dur_s:
            if row_dur > container_dur:
                container, container_dur = row, row_dur
        elif dur_s > row_dur and overlap >= CONTAINED_SHARE * row_dur:
            contained.append(row)
    return container, contained


def counted_workouts(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rows that count toward TSS / strain sums: not a piece of another source's workout."""
    return [r for r in rows if not r.get("duplicate_of")]


async def find_or_create_canonical_workout(
    db: Any,
    athlete_id: str,
    source: str,
    sport_type: str,
    started_at: datetime,
    elapsed_time_seconds: int,
    external_id: str | None = None,
    strava_activity_id: int | None = None,
    strava_activity_payload: dict | None = None,
    garmin_activity_id: int | None = None,
    distance_m: float | None = None,
) -> tuple[dict, bool]:
    row, created = await asyncio.to_thread(
        _find_or_create_canonical_workout_sync,
        db,
        athlete_id,
        source,
        sport_type,
        started_at,
        elapsed_time_seconds,
        external_id,
        strava_activity_id,
        strava_activity_payload,
        garmin_activity_id,
        distance_m,
    )
    # A new recording completes the matching planned session (same day, sport, similar
    # length). Best-effort: never fails the sync.
    if created and row.get("id"):
        from app.services.plan_matching import auto_match_safe

        await asyncio.to_thread(auto_match_safe, db, athlete_id, row["id"])
    return row, created


def _fetch_athlete_for_workout_sync(db: Any, athlete_id: str) -> dict[str, Any]:
    athlete_res = (
        db.table("athletes")
        .select("max_hr,resting_hr,threshold_hr,threshold_hr_source,threshold_pace,gender,hr_zone_method,ftp_watts,measurement_units,timezone_offset_min")
        .eq("id", athlete_id)
        .single()
        .execute()
    )
    return athlete_res.data if (athlete_res and athlete_res.data) else {}


# Columns whose change alters a workout's PMC / daily-strain contribution.
_METRIC_NUMERIC_COLUMNS = ("tss", "strain_score")
_METRIC_TOLERANCE = 0.01  # tss is NUMERIC(6,2): a stored value is rounded to 2 places


def _workout_update_changes_metrics(row: dict[str, Any], update_data: dict[str, Any]) -> bool:
    """Whether writing ``update_data`` over the stored ``row`` changes TSS, strain, start,
    duration or sport (keys whose value is None are not written, see
    ``_strip_none_update_values``). Unparseable values count as changed."""
    for key in _METRIC_NUMERIC_COLUMNS:
        new = update_data.get(key)
        if new is None:
            continue
        old = row.get(key)
        try:
            if old is None or abs(float(new) - float(old)) > _METRIC_TOLERANCE:
                return True
        except (TypeError, ValueError):  # expected: a non-numeric stored value
            return True
    new_dur = update_data.get("duration_seconds")
    if new_dur is not None and new_dur != row.get("duration_seconds"):
        return True
    new_sport = update_data.get("sport")
    if new_sport is not None and new_sport != row.get("sport"):
        return True
    new_start = update_data.get("started_at")
    if new_start is not None:
        a, b = _parse_workout_dt(new_start), _parse_workout_dt(row.get("started_at"))
        if a is None or b is None:
            return True
        if a.tzinfo is None:
            a = a.replace(tzinfo=timezone.utc)
        if b.tzinfo is None:
            b = b.replace(tzinfo=timezone.utc)
        if a != b:
            return True
    return False


def _workouts_update_by_id_sync(db: Any, workout_id: str, update_data: dict[str, Any]) -> None:
    payload = _strip_none_update_values(update_data)
    if payload:
        db.table("workouts").update(payload).eq("id", workout_id).execute()


MILE_KM = 1.609344


def _parse_pace_to_sec_per_km(pace: object, units: str | None = None) -> float:
    """
    Threshold pace ('5:00', '05:00', '5:00/km', '8:00/mi', or seconds) in seconds per km.

    The app stores threshold_pace in the athlete's own units (the profile field reads /mi for
    imperial athletes), so a bare value is per mile when ``units`` is 'imperial'. An explicit
    /km or /mi suffix wins. (It used to always be read as per km: an imperial 8:00/mi became
    8:00/km, and every pace-scored run's TSS came out ~2.6x too high.)
    Returns 0.0 for invalid inputs.
    """
    if pace is None:
        return 0.0
    per_mile = (units or "").strip().lower() == "imperial"
    if isinstance(pace, (int, float)):
        v = float(pace)
        return (v / MILE_KM if per_mile else v) if v > 0 else 0.0

    s = str(pace).strip().lower()
    if not s:
        return 0.0
    if any(x in s for x in ("/mi", "per mi", "min/mi", "mile")):
        per_mile = True
    elif "km" in s:
        per_mile = False
    for suffix in ("min/km", "per km", "/km", "km", "min/mi", "per mile", "per mi", "/mile", "/mi", "mile", "mi"):
        s = s.replace(suffix, "")
    s = s.strip()

    total = 0.0
    if ":" in s:
        parts = s.split(":")
        if len(parts) == 2:
            try:
                total = float(int(parts[0]) * 60 + int(parts[1]))
            except Exception:  # expected: unparseable pace string -> 0
                return 0.0
        else:
            return 0.0
    else:
        try:
            total = float(s)
        except Exception:  # expected: unparseable pace string -> 0
            return 0.0
    if total <= 0:
        return 0.0
    return total / MILE_KM if per_mile else total

def recalculate_tss_history(athlete_id: str, db, since: date | None = None):
    """
    Recalculate the athlete's PMC (CTL/ATL/TSB) history from their workouts' TSS,
    summed per local day, and write the rows that changed.

    The PMC extends through the athlete's local calendar "today": days after the last
    workout are filled with 0 TSS so CTL/ATL keep decaying and rows exist for today's
    date (avoiding bogus CTL = 0 and collapsed readiness scores on rest days).

    ``since``: the earliest (local) day whose workouts may have changed. Days before it
    take their daily TSS from the stored rows instead of re-reading every workout (see
    ``_recalculate_tss_history``), so the stored history before ``since`` is trusted, not
    repaired. Without ``since`` every workout is re-read (a full rebuild).
    """
    # Callers run this after changing workouts (re-scoring, provider updates, edits),
    # so it's where the cached start-up lists / Body payloads are retired: *after* the
    # PMC is written. Bumped first, a read in between re-cached the old PMC (the coach
    # context kept it for 10 minutes).
    from app.core.body_cache import bump_body_cache_sync

    try:
        # One rebuild per athlete at a time, across API replicas: an incremental run takes the
        # days before ``since`` from the stored rows, so it must not read them while another
        # rebuild is still to write. Serialized, a run that read a prefix missing some change
        # is always followed by that change's own rebuild, which starts no later than the
        # changed day and rewrites everything after it. Without the shared (Redis) lock, the
        # run is a full rebuild, which reads every workout itself.
        # Callers with ``since`` all run in the background, so they wait longer for the lock:
        # a run that gives up rebuilds unlocked, and a slow holder's later write can then
        # overwrite it with older data. Full-rebuild callers may be inside a request.
        # The wait covers both locks, so a request-path caller never waits behind a
        # background one for longer than its own bound.
        deadline = time.monotonic() + (_PMC_LOCK_WAIT_BACKGROUND_S if since is not None else _PMC_LOCK_WAIT_S)
        with _pmc_local_lock(athlete_id, deadline) as local, _pmc_shared_lock(athlete_id, deadline, enabled=local) as shared:
            if since is not None and not shared:
                since = None
            _recalculate_tss_history(athlete_id, db, since=since)
    finally:
        bump_body_cache_sync(athlete_id)


# In-process lock per athlete, dropped once no thread holds or waits on it (the map stays
# as small as the rebuilds in flight).
_PMC_LOCKS: dict[str, list] = {}  # athlete_id -> [lock, users]
_PMC_LOCKS_GUARD = threading.Lock()


@contextmanager
def _pmc_local_lock(athlete_id: str, deadline: float | None = None) -> Iterator[bool]:
    """Hold this process's lock for the athlete; yields whether it is held (False when
    another thread keeps it past ``deadline``, a time.monotonic() value)."""
    with _PMC_LOCKS_GUARD:
        entry = _PMC_LOCKS.setdefault(athlete_id, [threading.Lock(), 0])
        entry[1] += 1
    lock = entry[0]
    held = False
    try:
        if deadline is None:
            held = lock.acquire()
        else:
            held = lock.acquire(timeout=max(0.0, deadline - time.monotonic()))
        if not held:
            logger.info("[pmc] local lock busy for athlete %s; full rebuild", athlete_id)
        yield held
    finally:
        if held:
            lock.release()
        with _PMC_LOCKS_GUARD:
            entry[1] -= 1
            if entry[1] == 0:
                _PMC_LOCKS.pop(athlete_id, None)


# Shared lock: SET pmc_lock:<athlete> <token> NX PX, released only by its holder.
_PMC_LOCK_TTL_MS = 120_000  # a crashed holder blocks others this long at most
_PMC_LOCK_WAIT_S = 5.0  # then the waiter goes ahead with a full rebuild (request-path callers)
_PMC_LOCK_WAIT_BACKGROUND_S = 30.0  # callers that pass ``since`` (all in the background)
_PMC_LOCK_POLL_S = 0.1
_PMC_UNLOCK_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""


@contextmanager
def _pmc_shared_lock(athlete_id: str, deadline: float, enabled: bool = True) -> Iterator[bool]:
    """
    Hold the athlete's PMC lock in Redis for the block; yields whether it is held. False
    when not ``enabled``, Redis isn't configured or errors, or another holder keeps it past
    ``deadline`` (time.monotonic()); the caller then runs a full rebuild (correct without
    the lock, as before).
    """
    from app.core.redis import get_sync_redis

    r = get_sync_redis() if enabled else None
    key = f"pmc_lock:{athlete_id}"
    token = uuid.uuid4().hex
    held = False
    if r is not None:
        try:
            while True:
                if r.set(key, token, nx=True, px=_PMC_LOCK_TTL_MS):
                    held = True
                    break
                if time.monotonic() >= deadline:
                    logger.info("[pmc] lock busy for athlete %s; full rebuild", athlete_id)
                    break
                time.sleep(_PMC_LOCK_POLL_S)
        except Exception as exc:  # Redis down: no shared lock -> full rebuild
            logger.warning("[pmc] Redis lock failed for athlete %s; full rebuild: %s", athlete_id, exc)
    try:
        yield held
    finally:
        if held:
            try:
                r.eval(_PMC_UNLOCK_LUA, 1, key, token)
            except Exception as exc:  # expires after the TTL anyway
                logger.warning("[pmc] Redis unlock failed for athlete %s: %s", athlete_id, exc)


def pmc_since_for_instants(*instants: Any, margin: timedelta = timedelta(0)) -> date | None:
    """``since`` for ``recalculate_tss_history`` covering workouts that start at these
    instants (datetimes or ISO strings), ``margin`` earlier: the earliest UTC date minus a
    day, which is on or before its local date at any timezone offset. None when an instant
    doesn't parse or none is given (a full rebuild)."""
    days: list[date] = []
    for v in instants:
        if isinstance(v, datetime):
            dt = v
        elif v:
            try:
                dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
            except ValueError:  # expected: unparseable timestamp -> full rebuild
                return None
        else:
            continue
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc)
        days.append((dt - margin).date())
    return (min(days) - timedelta(days=1)) if days else None


# A saved workout can also delete heart-rate detections it overlaps and mark contained
# workouts duplicate_of it; those start before it, so its rebuild starts this much earlier.
# Bound: such a row overlaps the new workout, so it starts at most its own duration before
# it; with the extra day pmc_since_for_instants subtracts, rows up to ~7 days long are
# covered (a contained row is >= 80% inside the new workout, so it is never longer than
# 1.25x it). A longer one is left to the next full rebuild.
# Unchanged rows aren't rewritten, so the margin only costs a few more workout reads.
PMC_INGEST_MARGIN = timedelta(days=7)

# Stored ctl / atl / tsb / daily_tss are NUMERIC(_, 2): a row whose rounded values match
# is left alone.
_PMC_FIELDS = ("daily_tss", "ctl", "atl", "tsb")
_PMC_TOLERANCE = 0.001
# Workouts read before ``since``: the whole day before it, for the cross-source duplicate
# check and the stored-prefix check in ``_recalculate_tss_history``.
_PMC_LOOKBACK = timedelta(days=1)
# compute_ctl seeds from the mean of the first time_constant (42) days of the series.
_PMC_SEED_DAYS = 42
# Workouts inserted this recently before ``since`` may belong to a rebuild still running
# elsewhere (another API replica), so the stored rows can't be trusted to include them.
_PMC_RECENT_INSERT = timedelta(minutes=15)
_PMC_WORKOUT_COLUMNS = "started_at, tss, sport, source, duration_seconds, ended_at, duplicate_of"


def _pmc_row_unchanged(stored: dict[str, Any] | None, record: dict[str, Any]) -> bool:
    if not stored:
        return False
    for f in _PMC_FIELDS:
        v = stored.get(f)
        if v is None:
            return False
        try:
            if not abs(float(v) - record[f]) <= _PMC_TOLERANCE:  # NaN counts as changed
                return False
        except (TypeError, ValueError):  # expected: malformed stored value -> rewrite it
            return False
    return True


def _stored_pmc_date(row: dict[str, Any]) -> date | None:
    try:
        return date.fromisoformat(str(row.get("date") or "")[:10])
    except ValueError:  # expected: row without a date
        return None


def _local_workout_day(w: dict[str, Any], offset: int) -> date:
    return _local_day_of(datetime.fromisoformat(w["started_at"].replace("Z", "+00:00")), offset)


def _pmc_daily_tss(workout_rows: list[dict[str, Any]], offset: int) -> dict[date, float]:
    """TSS per local day of counted workouts, the same session from two sources once."""
    # A piece of another source's workout (duplicate_of, set at ingest) is in that one's TSS.
    workout_rows = counted_workouts(workout_rows)
    # The same session recorded by two sources must not count twice.
    from app.services.day_strain import drop_cross_source_duplicates

    daily_tss: dict[date, float] = {}
    for w in drop_cross_source_duplicates(workout_rows):
        d = _local_workout_day(w, offset)
        daily_tss[d] = daily_tss.get(d, 0.0) + (w["tss"] or 0.0)
    return daily_tss


def _incremental_pmc_tss(
    db, athlete_id: str, since: date, offset: int, stored: dict[date, dict[str, Any]], span: dict[str, Any]
) -> dict[date, float] | None:
    """
    Daily TSS for an incremental rebuild from ``since``: stored daily_tss before it, workouts
    from it on. None (rebuild in full) unless the stored rows look current: they cover every
    day from the athlete's first workout day to ``since - 1``, the day before ``since``
    matches its workouts (catches a timezone change or a stale row at the boundary), and no
    workout before ``since`` was inserted in the last few minutes (its rebuild may not have
    written yet). Adds the workout rows it reads to ``span["rows_read"]``.
    """
    if not stored:
        return None
    first = min(stored)
    if since <= first:
        return None
    prior = [d for d in stored if d < since]
    # Dates are unique, so first..since-1 is covered iff the count matches.
    if len(prior) != (since - first).days:
        return None
    try:
        prefix = {d: float(stored[d].get("daily_tss") or 0.0) for d in prior}
    except (TypeError, ValueError):  # expected: malformed stored row -> full rebuild
        return None

    # The stored history must start on the first counted workout's day (not on old seed rows).
    head = (
        db.table("workouts").select("started_at, duplicate_of").eq("athlete_id", athlete_id)
        .order("started_at").limit(20).execute()
    )
    head_data = (head.data if head else None) or []
    span["rows_read"] += len(head_data)
    head_rows = counted_workouts(head_data)
    if not head_rows or _local_workout_day(head_rows[0], offset) != first:
        return None

    since_utc = datetime(since.year, since.month, since.day, tzinfo=timezone.utc) - timedelta(minutes=offset)
    lower = since_utc - _PMC_LOOKBACK
    recent = (
        db.table("workouts").select("started_at").eq("athlete_id", athlete_id)
        .gte("created_at", (datetime.now(timezone.utc) - _PMC_RECENT_INSERT).isoformat())
        .lt("started_at", lower.isoformat()).limit(1).execute()
    )
    if recent and recent.data:
        span["rows_read"] += len(recent.data)
        return None

    workout_rows = _fetch_all_rows(
        lambda: db.table("workouts")
        .select(_PMC_WORKOUT_COLUMNS)
        .eq("athlete_id", athlete_id)
        .gte("started_at", lower.isoformat())
        .order("started_at")
    )
    span["rows_read"] += len(workout_rows)
    fresh = _pmc_daily_tss(workout_rows, offset)
    # The lookback covers exactly the local day before ``since``: it must match its stored row.
    day_before = since - timedelta(days=1)
    if abs(fresh.get(day_before, 0.0) - prefix[day_before]) > 0.005:
        return None
    daily = {d: t for d, t in fresh.items() if d >= since}
    daily.update(prefix)
    return daily


def _recalculate_tss_history(athlete_id: str, db, since: date | None = None) -> None:
    """
    Rebuild the PMC and write the rows that changed.

    Full rebuild: every workout's TSS, summed per local day from the first workout to
    today, run through compute_ctl / compute_atl (seeded with the mean of the first 42 /
    7 days, so every row depends on the whole history).

    With ``since``: the same series, but days before ``since`` take their TSS from the
    stored rows' daily_tss and only workouts from ``since`` on are read. Workout TSS is
    NUMERIC(6,2), so a stored daily_tss (the day's sum rounded to 2 places) is the exact
    sum, and the CTL/ATL recurrence (seed included) runs over the same daily series as a
    full rebuild. It is not seeded from a stored CTL/ATL: those are rounded, and seeding
    from them drifts from the full rebuild (and compounds as each day seeds from the last).
    Rows from ``since`` on are written, or every row when ``since`` is inside the 42-day seed
    window. Either way, only rows whose rounded values changed are upserted. Falls back to
    the full rebuild when the stored rows don't look current (``_incremental_pmc_tss``).
    """
    with perf_span("pmc_rebuild", athlete_id=athlete_id, since=since.isoformat() if since else None) as span:
        athlete_res = db.table("athletes").select("timezone_offset_min").eq("id", athlete_id).single().execute()
        offset = (athlete_res.data.get("timezone_offset_min") or 0) if athlete_res and athlete_res.data else 0

        stored_rows = _fetch_all_rows(
            lambda: db.table("tss_history")
            .select("date, daily_tss, ctl, atl, tsb")
            .eq("athlete_id", athlete_id)
            .order("date")
        )
        span.update(incremental=False, rows_read=len(stored_rows), rows_upserted=0)
        stored: dict[date, dict[str, Any]] = {}
        for r in stored_rows:
            d = _stored_pmc_date(r)
            if d is not None:
                stored[d] = r

        # 1-2. TSS per local day: incrementally from ``since``, else from every workout
        incremental = _incremental_pmc_tss(db, athlete_id, since, offset, stored, span) if since is not None else None
        if incremental is not None:
            daily_tss = incremental
        else:
            workout_rows = _fetch_all_rows(
                lambda: db.table("workouts")
                .select(_PMC_WORKOUT_COLUMNS)
                .eq("athlete_id", athlete_id)
                .order("started_at")
            )
            span["rows_read"] += len(workout_rows)
            if not counted_workouts(workout_rows):
                # The last workout was deleted: the old CTL/ATL would otherwise stay forever.
                db.table("tss_history").delete().eq("athlete_id", athlete_id).execute()
                return
            daily_tss = _pmc_daily_tss(workout_rows, offset)
        span["incremental"] = incremental is not None

        if not daily_tss:
            return

        # 3. Recalculate PMC with New proprietary Seeding Strategy
        start_date = min(daily_tss)
        end_date = max(daily_tss)

        today_local = (datetime.now(timezone.utc) + timedelta(minutes=offset)).date()
        end_date = max(end_date, today_local)

        # Extract TSS series as numpy array for compute_ctl/atl
        # Fill in missing days with 0.0
        n_days = (end_date - start_date).days + 1
        tss_series = np.array([daily_tss.get(start_date + timedelta(days=i), 0.0) for i in range(n_days)])
        ctl_series = compute_ctl(tss_series)
        atl_series = compute_atl(tss_series)

        # Incrementally, only days from ``since`` on can change, unless ``since`` is inside the
        # seed window (compute_ctl's mean of the first 42 days; ATL's 7 are within it).
        write_from = start_date
        if incremental is not None and since >= start_date + timedelta(days=_PMC_SEED_DAYS):
            write_from = since
        records = []
        for i in range((write_from - start_date).days, n_days):
            current = start_date + timedelta(days=i)
            ctl = ctl_series[i]
            atl = atl_series[i]
            record = {
                "athlete_id": athlete_id,
                "date": current.isoformat(),
                "daily_tss": round(float(tss_series[i]), 2),
                "ctl": round(float(ctl), 2),
                "atl": round(float(atl), 2),
                "tsb": round(float(ctl - atl), 2),
            }
            if not _pmc_row_unchanged(stored.get(current), record):
                records.append(record)
        span["rows_upserted"] = len(records)

        # 4. Save to tss_history table
        if incremental is None:
            # Remove any stale rows that predate the earliest real workout (e.g. onboarding seeds).
            # The upsert below covers start_date..today; anything before start_date is orphaned mock data.
            db.table("tss_history").delete().eq("athlete_id", athlete_id).lt("date", start_date.isoformat()).execute()
        if records:
            db.table("tss_history").upsert(records, on_conflict="athlete_id,date").execute()

def workout_ftp(given: Any, profile: Any) -> int | None:
    """FTP to score a workout's power with: the one given with it, else the profile's, else None."""
    for v in (given, profile):
        try:
            n = int(v)
        except (TypeError, ValueError):  # expected: missing FTP, try the next
            continue
        if n > 0:
            return n
    return None


async def process_and_save_workout(
    payload: WorkoutPayload,
    athlete_id: str,
    db: Any,
    skip_tss_recalc: bool = False,
    skip_daily_strain_refresh: bool = False,
    recompute: bool = False,
    *,
    athlete: dict[str, Any] | None = None,
    anchor_history: list[dict[str, Any]] | None = None,
    outcome: dict[str, Any] | None = None,
) -> str:
    """Save a workout and its derived metrics.

    ``recompute``: re-scoring a stored workout (reprocess / backfill). Its TSS and strain then
    replace the stored ones even when the payload's source ranks below the row's primary source
    (a re-save as the creating provider otherwise had its recomputed values dropped).

    ``athlete`` / ``anchor_history``: the athlete's scoring row (``_fetch_athlete_for_workout_sync``)
    and anchor history (``anchor_history.load_history``), for batch callers that score many
    workouts of one athlete; each is read from the database when not given.

    ``outcome``: when given, filled with ``created`` (a new row) and ``changed`` (created, or
    the stored TSS / strain / start / duration / sport changed), so a poll can tell new data
    from a re-seen activity.
    """
    tss = 0.0
    wt_raw = (payload.workout_type or "").strip()
    low = wt_raw.lower()
    if low in ("gym", "strength_training"):
        wt_raw = "strength"
    elif low in ("mobility", "yoga", "stretching", "stretch", "pilates"):
        wt_raw = "mobility"
    canonical = normalize_sport(wt_raw)
    mapped_sport = _sport_for_db(canonical)

    start_utc = getattr(payload, "started_at", None) or payload.start_time
    if start_utc.tzinfo is None:
        start_utc = start_utc.replace(tzinfo=timezone.utc)

    dedupe_dur = int(
        max(0, (payload.duration_seconds or getattr(payload, "elapsed_time", None) or 0))
    )
    source = payload.source or "manual"
    external_id = str(payload.external_id) if payload.external_id else None
    strava_int = int(payload.strava_activity_id) if payload.strava_activity_id is not None else None
    garmin_int = int(payload.garmin_activity_id) if payload.garmin_activity_id is not None else None

    row, created = await find_or_create_canonical_workout(
        db,
        athlete_id,
        source,
        canonical,
        start_utc,
        dedupe_dur,
        external_id,
        strava_int,
        None,
        garmin_int,
        distance_m=payload.distance_m,
    )
    workout_id = row["id"]

    hr_zone_0_raw = int(getattr(payload, "hr_zone_0_pct", None) or 0)
    hr_zones = {
        1: None
        if (payload.hr_zone_1_pct is None and hr_zone_0_raw == 0)
        else int(payload.hr_zone_1_pct or 0) + hr_zone_0_raw,
        2: payload.hr_zone_2_pct,
        3: payload.hr_zone_3_pct,
        4: payload.hr_zone_4_pct,
        5: payload.hr_zone_5_pct,
    }
    has_hr_zones = any(v is not None for v in hr_zones.values())

    if athlete is None:
        athlete = await asyncio.to_thread(_fetch_athlete_for_workout_sync, db, athlete_id)

    anchor_max_hr = athlete.get("max_hr") or payload.max_hr
    anchor_resting_hr = athlete.get("resting_hr")
    anchor_threshold_hr = athlete.get("threshold_hr")
    anchor_threshold_hr_source = athlete.get("threshold_hr_source")
    anchor_gender = athlete.get("gender")
    # FTP / threshold pace in effect on the workout's date (anchor history, else the profile).
    from app.services.anchor_history import anchors_on, load_history, local_day

    if anchor_history is None:
        anchor_history = await asyncio.to_thread(load_history, db, athlete_id)
    anchors = anchors_on(
        anchor_history,
        local_day(start_utc, athlete.get("timezone_offset_min")),
        athlete,
    )
    threshold_pace_sec_km = _parse_pace_to_sec_per_km(anchors.get("threshold_pace"), anchors.get("measurement_units"))
    # Power TSS uses the FTP given with the workout, else the athlete's FTP on that date. With
    # neither, power isn't scored and the heart-rate / pace / provider TSS below applies instead.
    ftp = workout_ftp(payload.ftp_at_time, anchors.get("ftp_watts"))

    if canonical == "bike" and payload.normalized_power and ftp:
        tss = compute_tss_power(payload.duration_seconds, payload.normalized_power, ftp)
    elif (
        mapped_sport == "run"
        and payload.duration_seconds
        and payload.avg_pace_sec_km
        and threshold_pace_sec_km > 0
    ):
        tss = compute_trss_pace(
            duration_sec=payload.duration_seconds,
            avg_pace_sec_km=float(payload.avg_pace_sec_km),
            threshold_pace_sec_km=float(threshold_pace_sec_km),
        )
    elif has_hr_zones and payload.duration_seconds:
        safe_hr_zones = {k: float(v or 0.0) for k, v in hr_zones.items()}

        zone_minutes = {
            k: (v / 100.0) * (payload.duration_seconds / 60.0) for k, v in safe_hr_zones.items()
        }
        # hr_zone_N_pct came from the device using its own zone boundaries at sync time.
        # If the athlete later changes hr_zone_method, these percents are not recomputed (staleness);
        # stream-derived zone analysis still uses current athlete zones.
        tss = compute_hrss_from_zones(
            zone_minutes=zone_minutes,
            max_hr=int(anchor_max_hr or 0),
            resting_hr=int(anchor_resting_hr or 0),
            threshold_hr=int(anchor_threshold_hr or 0),
            sport=mapped_sport,
            gender=anchor_gender,
            threshold_hr_source=anchor_threshold_hr_source,
            hr_zone_method=athlete.get("hr_zone_method"),
        )
    elif canonical == "row" and payload.average_power and payload.duration_seconds and ftp:
        # Plain power TSS, no sport multiplier.
        tss = compute_tss_power(payload.duration_seconds, int(payload.average_power), ftp)
    elif getattr(payload, "tss", None):
        tss = getattr(payload, "tss")

    duration_seconds = payload.duration_seconds
    ended_at = payload.ended_at
    if ended_at is None and start_utc and duration_seconds:
        ended_at = start_utc + timedelta(seconds=duration_seconds)
    if duration_seconds is None and start_utc and ended_at:
        duration_seconds = int(max(0, (ended_at - start_utc).total_seconds()))

    dedupe_dur_final = int(max(0, duration_seconds or 0))
    if ended_at is None:
        ended_at = start_utc + timedelta(seconds=dedupe_dur_final)

    # Session RPE: the payload's RPE fills or updates it, else the stored one stays.
    stored_rpe = None if created else row.get("rpe")
    stored_rpe_source = None if created else row.get("rpe_source")
    rpe_update: dict[str, Any] = {}
    incoming_rpe = getattr(payload, "rpe", None)
    incoming_rpe_source = getattr(payload, "rpe_source", None) or ("user" if source == "manual" else "vendor")
    # The athlete's own RPE (set in the app, or told to the coach) is never replaced by a provider's,
    # including one they cleared (rpe_source 'user' with no rpe).
    user_rpe_kept = stored_rpe_source in ("user", "coach") and incoming_rpe_source == "vendor"
    if incoming_rpe is not None and not user_rpe_kept:
        rpe_update = {"rpe": round(float(incoming_rpe), 1), "rpe_source": incoming_rpe_source}
        effective_rpe = rpe_update["rpe"]
    else:
        effective_rpe = stored_rpe

    # Strain = heart-rate load (zones) + neuromuscular load (sport x minutes x RPE). A workout
    # without zones still gets its neuromuscular part, so a hand-logged lift scores.
    strain_fields: dict[str, Any] = {}
    stored_zones = {} if created else {i: row.get(f"hr_zone_{i}_pct") for i in range(1, 6)}
    stored_zones = {i: v for i, v in stored_zones.items() if v is not None}
    if has_hr_zones and duration_seconds:
        strain_fields = workout_strain_fields(mapped_sport, duration_seconds, hr_zones, effective_rpe)
    elif stored_zones and duration_seconds:
        # A re-sync without zones (Garmin's activity summary has none; they come from the FIT
        # stream, which the poll doesn't download again) must not reset the strain the stream
        # gave this workout to 0: recompute it from the zones already stored.
        strain_fields = workout_strain_fields(mapped_sport, duration_seconds, stored_zones, effective_rpe)
    elif duration_seconds and (created or recompute or not row.get("strain_score") or rpe_update):
        # No heart rate at all: only the neuromuscular part (a hand-logged lift still scores).
        # A plain re-sync keeps a strain already stored.
        strain_fields = workout_strain_fields(mapped_sport, duration_seconds, None, effective_rpe)
    elif created:
        strain_fields = {"strain_score": 0}
    strain_score = strain_fields.get("strain_score")

    # Likewise a TSS this payload can't derive (0.0) never replaces one already stored, e.g. the
    # heart-rate TSS the FIT stream gave an indoor row or a strength session.
    if not created and not tss and row.get("tss"):
        tss = None

    # Strip Nones only (_strip_none_update_values); keep tss/strain_score when they are 0.
    update_data: dict[str, Any] = {
        "sport": mapped_sport,
        "title": getattr(payload, "title", None),
        "started_at": start_utc.isoformat(),
        "ended_at": ended_at.isoformat() if ended_at else None,
        "duration_seconds": duration_seconds,
        "distance_m": payload.distance_m,
        "elevation_gain_m": payload.elevation_gain_m,
        "calories": payload.calories,
        "avg_power_w": payload.average_power,
        "avg_hr": payload.average_hr,
        "max_hr": payload.max_hr,
        "norm_power_w": payload.normalized_power,
        "avg_pace_sec_km": payload.avg_pace_sec_km,
        "tss": tss,
        "strain_score": strain_score,
        "strain_load_cv": strain_fields.get("strain_load_cv"),
        "strain_load_nm": strain_fields.get("strain_load_nm"),
        **rpe_update,
        "hr_zone_1_pct": hr_zones.get(1),
        "hr_zone_2_pct": hr_zones.get(2),
        "hr_zone_3_pct": hr_zones.get(3),
        "hr_zone_4_pct": hr_zones.get(4),
        "hr_zone_5_pct": hr_zones.get(5),
    }

    update_data = _quality_filter_workout_update(row, source, update_data, recompute=recompute)
    if not created and source != "manual":
        update_data = _drop_user_edited_fields(row, update_data)
    if "strain_score" not in update_data:
        # The loads travel with the score they make up: when the score is kept, so are they.
        update_data.pop("strain_load_cv", None)
        update_data.pop("strain_load_nm", None)
    if outcome is not None:
        outcome["created"] = created
        outcome["changed"] = created or _workout_update_changes_metrics(row, update_data)
    await asyncio.to_thread(_workouts_update_by_id_sync, db, workout_id, update_data)
    # Post-workout debrief. Batch/backfill callers pass skip_tss_recalc, and
    # post_workout_debrief also checks recency and claims each workout once, so history
    # never notifies.
    if not skip_tss_recalc:
        from app.services.coach_notifications import post_workout_debrief

        spawn_background(post_workout_debrief(db, athlete_id, str(workout_id)))
    # In batch contexts (Strava/WHOOP backfill) the caller recalculates TSS once at the end.
    if not skip_tss_recalc:
        # Only days from this workout's (old or new) start can change (and the rows its
        # save merged or removed, which start a little before it).
        pmc_since = pmc_since_for_instants(start_utc, row.get("started_at"), margin=PMC_INGEST_MARGIN)
        spawn_background(asyncio.to_thread(recalculate_tss_history, athlete_id, db, since=pmc_since))
    if not skip_daily_strain_refresh:
        spawn_background(
            asyncio.to_thread(_refresh_daily_strain_for_instant_sync, db, athlete_id, start_utc)
        )
    # Every provider's workouts land here: the cached Heart rate day shows them.
    from app.core.body_cache import bump_body_cache

    spawn_background(bump_body_cache(athlete_id))
    return str(workout_id)


# One biometrics merge per (athlete, day) at a time, across API replicas. The merge reads
# the stored day, combines it with the payload and writes every field back, so two pushes
# for the same day (HRV and dailies, say) that both read the day before either wrote each
# computed their scores without the other's values. The final write is a field-level merge
# (merge_biometrics_day) either way, so a writer that can't get the lock (Redis down, or a
# holder past the wait) still never wipes stored values; the lock keeps the derived scores
# (recovery, readiness) computed from all of the day's inputs.
_BIO_LOCK_TTL_MS = 60_000  # a crashed holder blocks others this long at most
_BIO_LOCK_WAIT_S = 15.0
_BIO_LOCK_POLL_S = 0.05
_BIO_LOCKS: dict[str, list] = {}  # "athlete:day" -> [lock, users]
_BIO_LOCKS_GUARD = threading.Lock()


@contextmanager
def _biometrics_day_lock(athlete_id: str, day: date) -> Iterator[bool]:
    """Hold this process's lock and the shared (Redis) lock for the athlete's day. Yields
    whether the day is serialized across replicas (False: waited too long, or no Redis;
    the caller goes ahead, protected by the field-level merge)."""
    from app.core.redis import get_sync_redis

    key = f"{athlete_id}:{day.isoformat()}"
    deadline = time.monotonic() + _BIO_LOCK_WAIT_S
    with _BIO_LOCKS_GUARD:
        entry = _BIO_LOCKS.setdefault(key, [threading.Lock(), 0])
        entry[1] += 1
    local = entry[0]
    local_held = local.acquire(timeout=_BIO_LOCK_WAIT_S)
    r = None
    token = uuid.uuid4().hex
    shared_held = False
    try:
        r = get_sync_redis() if local_held else None
        if r is not None:
            try:
                while True:
                    if r.set(f"bio_lock:{key}", token, nx=True, px=_BIO_LOCK_TTL_MS):
                        shared_held = True
                        break
                    if time.monotonic() >= deadline:
                        logger.info("[biometrics] day lock busy athlete_id=%s date=%s; merging unlocked", athlete_id, day)
                        break
                    time.sleep(_BIO_LOCK_POLL_S)
            except Exception as exc:  # Redis down: the field-level merge still applies
                logger.warning("[biometrics] day lock unavailable athlete_id=%s: %s", athlete_id, type(exc).__name__)
        yield shared_held
    finally:
        if shared_held:
            try:
                r.eval(_PMC_UNLOCK_LUA, 1, f"bio_lock:{key}", token)
            except Exception as exc:  # expires after the TTL anyway
                logger.warning("[biometrics] day unlock failed athlete_id=%s: %s", athlete_id, type(exc).__name__)
        if local_held:
            local.release()
        with _BIO_LOCKS_GUARD:
            entry[1] -= 1
            if entry[1] == 0:
                _BIO_LOCKS.pop(key, None)


def process_and_save_biometrics(
    payload: DailyBiometrics,
    athlete_id: str,
    db,
    *,
    skip_pmc_recalc: bool = False,
    propagate_forward: bool = True,
    via_garmin_api: bool = False,
):
    """Save a day's biometrics, then retire the cached start-up lists / Body payloads.

    ``propagate_forward``: when the day's sleep debt or strain changed, bring the following
    nights' sleep need / debt / score up to date (a full reprocess, which walks every day in
    order anyway, turns it off).
    ``via_garmin_api``: the payload came through the official Garmin API; the row's
    ``via_garmin_api`` marker is set in the same write as the values (never cleared here).
    Serialized per (athlete, day) across replicas (_biometrics_day_lock)."""
    try:
        with _biometrics_day_lock(athlete_id, payload.date):
            return _process_and_save_biometrics(
                payload, athlete_id, db, skip_pmc_recalc=skip_pmc_recalc,
                propagate_forward=propagate_forward, via_garmin_api=via_garmin_api,
            )
    finally:
        # After the writes (a bump first could let a read re-cache the old day).
        from app.core.body_cache import bump_body_cache_sync

        bump_body_cache_sync(athlete_id)


def _process_and_save_biometrics(
    payload: DailyBiometrics,
    athlete_id: str,
    db,
    *,
    skip_pmc_recalc: bool = False,
    propagate_forward: bool = True,
    via_garmin_api: bool = False,
) -> dict[str, Any]:
    # 1. Handle Sleep Periods (if sleep data is present)
    has_sleep_session = payload.sleep_bedtime is not None and payload.sleep_wakeup is not None
    
    if has_sleep_session:
        # Save this specific session to sleep_periods table
        # We use a helper to extract the session-specific fields
        
        # Calculate durations from timestamps to ensure consistency
        in_bed_min = 0
        if payload.sleep_bedtime and payload.sleep_wakeup:
            delta = payload.sleep_wakeup - payload.sleep_bedtime
            in_bed_min = int(round(delta.total_seconds() / 60.0))
        
        # Derive actual sleep duration: Time in Bed * (1 - Awake%)
        # This ensures mathematical integrity: Asleep + Awake = In Bed
        awake_pct = _awake_share(payload.sleep_awake_pct)
        actual_sleep_min = int(round(in_bed_min * (1.0 - (awake_pct / 100.0))))
        
        # If payload already has a duration, we might prefer it IF it's consistent, 
        # but the user specifically asked for the backend to handle the math.
        session_duration = actual_sleep_min
        
        session_data = {
            "athlete_id": athlete_id,
            "date": payload.date.isoformat(),
            "started_at": payload.sleep_bedtime.isoformat() if payload.sleep_bedtime else None,
            "ended_at": payload.sleep_wakeup.isoformat() if payload.sleep_wakeup else None,
            "duration_min": session_duration,
            "in_bed_min": in_bed_min,
            "score": payload.sleep_score,
            "deep_pct": payload.sleep_deep_pct,
            "rem_pct": payload.sleep_rem_pct,
            "light_pct": payload.sleep_light_pct,
            "awake_pct": payload.sleep_awake_pct,
            "is_nap": payload.is_nap or False,
            "source": payload.source,
            "external_id": getattr(payload, "external_id", None) or f"{payload.source}_{payload.sleep_bedtime.timestamp() if payload.sleep_bedtime else payload.date.isoformat()}"
        }
        try:
            db.table("sleep_periods").upsert(session_data, on_conflict="athlete_id,source,external_id").execute()
        except Exception:  # noqa: BLE001
            # Don't let one sleep-period write sink the whole day (HRV, RHR, recovery).
            # The night still counts below via the payload's own totals.
            logger.warning(
                "[biometrics] sleep_periods upsert failed athlete_id=%s date=%s external_id=%s",
                athlete_id,
                payload.date,
                session_data.get("external_id"),
                exc_info=True,
            )

    # 2. Fetch All Sleep Periods for the biological day to aggregate
    all_periods_res = db.table("sleep_periods").select("*").eq("athlete_id", athlete_id).eq("date", payload.date.isoformat()).execute()
    all_periods = []
    if all_periods_res and all_periods_res.data:
        all_periods = all_periods_res.data
    # One source per night. With Garmin and WHOOP both connected each writes its own
    # period for the same sleep, and summing them doubled time asleep / in bed.
    all_periods = _periods_from_best_source(all_periods)
    # Naps don't belong to the night: they stay out of its time asleep / in bed, stages and
    # sleep score, and only pay down sleep debt (below).
    nap_sleep_min = 0.0
    for p in all_periods:
        if p.get("is_nap"):
            nap_in_bed = float(p.get("in_bed_min") or p.get("duration_min") or 0)
            nap_sleep_min += max(0.0, nap_in_bed * (1.0 - _awake_share(p.get("awake_pct")) / 100.0))
    all_periods = [p for p in all_periods if not p.get("is_nap")]

    total_sleep_min = 0
    total_in_bed_min = 0
    total_awake_min = 0
    weighted_deep = 0.0
    weighted_rem = 0.0
    weighted_light = 0.0
    weighted_awake = 0.0
    # Asleep minutes of periods that came with stages. A period without stages (a nap, an
    # unstaged night) used to count as 0% deep / 0% REM, which then scored the night with the
    # strict architecture formula and its 0.25 penalty for no restorative sleep.
    # Stage percentages (Garmin, WHOOP) are shares of time *asleep* (deep + REM + light =
    # 100), so periods are weighted by their asleep minutes, not their time in bed.
    staged_asleep = 0.0
    
    main_sleep = None
    max_in_bed = -1
    
    for p in all_periods:
        in_bed = p.get("in_bed_min") or p.get("duration_min") or 0
        total_in_bed_min += in_bed
        
        # Calculate awake minutes for this period to ensure consistency
        awake_pct = _awake_share(p.get("awake_pct"))
        awake_min = (awake_pct / 100.0) * in_bed
        total_awake_min += awake_min
        
        # Weight stage percentages by asleep minutes (stages only over periods that have them)
        if p.get("deep_pct") is not None or p.get("rem_pct") is not None:
            asleep = max(0.0, in_bed - awake_min)
            staged_asleep += asleep
            weighted_deep += (p.get("deep_pct") or 0) * asleep
            weighted_rem += (p.get("rem_pct") or 0) * asleep
            weighted_light += (p.get("light_pct") or 0) * asleep
        weighted_awake += awake_pct * in_bed
        
        if in_bed > max_in_bed:
            max_in_bed = in_bed
            main_sleep = p

    # Final aggregated architecture (stages weighted by asleep minutes, awake by in-bed)
    agg_deep = round(weighted_deep / staged_asleep, 1) if staged_asleep > 0 else None
    agg_rem = round(weighted_rem / staged_asleep, 1) if staged_asleep > 0 else None
    agg_light = round(weighted_light / staged_asleep, 1) if staged_asleep > 0 else None
    agg_awake = round(weighted_awake / total_in_bed_min, 1) if total_in_bed_min > 0 else None

    # Time Asleep MUST equal Time in Bed minus Awake Time
    total_sleep_min = int(round(max(0.0, total_in_bed_min - total_awake_min)))
    # A nap payload's duration is the nap, never the night.
    payload_night_min = None if payload.is_nap else payload.sleep_duration_min
    if not all_periods and payload_night_min is None:
        # No sleep input at all (e.g. an HRV-only or weight-only payload): leave the
        # sleep fields unset so they can't overwrite a real night with 0.
        total_sleep_min = None
        total_in_bed_min = None
        total_awake_min = 0.0
    if not all_periods and payload_night_min is not None:
        total_sleep_min = int(max(0, payload_night_min))
        total_in_bed_min = int(max(0, payload.sleep_in_bed_min or total_sleep_min))
        awake_pct = _awake_share(payload.sleep_awake_pct)
        total_awake_min = max(0.0, total_in_bed_min - total_sleep_min)
        if total_awake_min == 0.0 and 0.0 < awake_pct < 100.0:
            # Duration-only night with an awake share of time in bed: the reported duration
            # is time asleep, so time in bed is asleep / (1 - awake%). (Taking awake off the
            # asleep minutes again turned a reported 420 into 392.)
            total_in_bed_min = int(round(total_sleep_min / (1.0 - awake_pct / 100.0)))
            total_awake_min = float(total_in_bed_min - total_sleep_min)
        agg_deep = payload.sleep_deep_pct
        agg_rem = payload.sleep_rem_pct
        agg_light = payload.sleep_light_pct
        agg_awake = payload.sleep_awake_pct


    # 3 + 4. Fetch prev day's biometrics, 42d history, and athlete profile in parallel.
    # These three reads are fully independent, so we fan them out across a small
    # ThreadPoolExecutor and gather. Cuts ~2x off the wall time of this section.
    prev_date = payload.date - timedelta(days=1)
    start_date_42d = (payload.date - timedelta(days=42)).isoformat()

    with ThreadPoolExecutor(max_workers=3) as _ex:
        _prev_fut = _ex.submit(
            db.table("biometrics")
            .select("sleep_debt_min, strain_score")
            .eq("athlete_id", athlete_id)
            .eq("date", prev_date.isoformat())
            .maybe_single()
            .execute
        )
        _history_fut = _ex.submit(
            db.table("biometrics")
            .select("date, resting_hr, hrv_rmssd, skin_temp")
            .eq("athlete_id", athlete_id)
            .gte("date", start_date_42d)
            .order("date")
            .execute
        )
        _athlete_fut = _ex.submit(
            db.table("athletes").select("*").eq("id", athlete_id).single().execute
        )
        prev_res = _prev_fut.result()
        history_res = _history_fut.result()
        athlete_res = _athlete_fut.result()

    prev_debt = 0.0
    prev_strain = 0
    if prev_res and prev_res.data:
        prev_debt = prev_res.data.get("sleep_debt_min") or 0.0
        # Priority: Astraphe AI Custom Strain Score
        prev_strain = prev_res.data.get("strain_score") or 0
    
    athlete_data = athlete_res.data if athlete_res else {}

    # 7. Merge with the stored row first: today's HRV / resting HR for the baseline are the
    # merged values. (The incoming payload's were used, so a sleep-only or weight-only
    # webhook left today's HRV out of its own baseline and recovery depended on the order
    # the webhooks arrived in.)
    existing_res = db.table("biometrics").select("*").eq("athlete_id", athlete_id).eq("date", payload.date.isoformat()).maybe_single().execute()
    existing = {}
    if existing_res and existing_res.data:
        existing = existing_res.data
    metric_sources = dict(existing.get("metric_sources") or {})
    incoming_source = payload.source or "manual"
    final_hrv, hrv_source = _choose_biometric_metric(
        existing, metric_sources, "hrv_rmssd", payload.hrv_rmssd, incoming_source
    )
    final_rhr, rhr_source = _choose_biometric_metric(
        existing, metric_sources, "resting_hr", payload.resting_hr, incoming_source
    )

    from app.services.hr_anchors import MIN_RHR_READINGS, plausible_rhr_values, rhr_is_plausible

    # Only days *before* this one: the query has no upper bound, so reprocessing an
    # old date used to build its baseline from later days, and the stored copy of
    # today was counted on top of today's value appended below (shrinking z-scores).
    payload_iso = payload.date.isoformat()
    history_rows = (history_res.data if history_res else None) or []
    prior_rows = [row for row in history_rows if str(row.get("date") or "")[:10] < payload_iso]
    # Implausible resting HR (a watch not worn overnight: 129, 94 against a ~70 baseline)
    # stays out of the baseline and the profile.
    prior_rhrs = plausible_rhr_values([row.get("resting_hr") for row in prior_rows])
    prior_hrvs = [float(row["hrv_rmssd"]) for row in prior_rows if (row.get("hrv_rmssd") or 0) > 0]
    today_rhr_ok = final_rhr is not None and rhr_is_plausible(final_rhr, prior_rhrs)
    today_hrv_ok = final_hrv is not None and float(final_hrv) > 0
    rhrs = prior_rhrs + ([float(final_rhr)] if today_rhr_ok else [])
    hrvs = prior_hrvs + ([float(final_hrv)] if today_hrv_ok else [])
    baseline_rhr = calculate_rhr_baseline(rhrs) if rhrs else 50.0
    baseline_hrv = calculate_hrv_baseline(hrvs) if hrvs else 65.0
    # Z-scores against the athlete's own history, once there is enough of it; until then
    # (or for an implausible reading) z = 0, a neutral day. The 65 ms / 50 bpm defaults
    # with SD 1 scored a first day's 40 ms HRV as z = -25: recovery 2.
    if today_hrv_ok and len(prior_hrvs) >= MIN_BASELINE_READINGS:
        hrv_avg_30d, hrv_std_30d = compute_ewma_stats(np.array(hrvs[-30:], dtype=float), span=30)
    else:
        hrv_avg_30d, hrv_std_30d = (float(final_hrv) if final_hrv is not None else baseline_hrv), 1.0
    if today_rhr_ok and len(prior_rhrs) >= MIN_BASELINE_READINGS:
        rhr_avg_30d, rhr_std_30d = compute_ewma_stats(np.array(rhrs[-30:], dtype=float), span=30)
    else:
        rhr_avg_30d, rhr_std_30d = (float(final_rhr) if final_rhr is not None else baseline_rhr), 1.0

    # Skin temp deviation: only Garmin reports this natively (avgSkinTempDeviationC,
    # set on the payload already). Sources that report an absolute skin_temp
    # instead (WHOOP's skin_temp_celsius, intervals.icu) get normalized into the
    # same "delta from personal baseline" signal so both act as the same thing
    # downstream. Baseline is the average over the 7 calendar days *before* today
    # (today's own stored value is excluded, so a re-sync can't bias its own
    # baseline) -- mirrors mobile's baselineWindowVals()/baselineAvg7d(), including
    # skipping missing and 0 readings (unlike the HRV/RHR baselines above, which
    # fold today's value into their own average by design).
    incoming_skin_temp_deviation_c = payload.skin_temp_deviation_c
    if (
        incoming_skin_temp_deviation_c is None
        and payload.skin_temp is not None
        and history_res
        and history_res.data
    ):
        window_start = (payload.date - timedelta(days=7)).isoformat()
        window_end = (payload.date - timedelta(days=1)).isoformat()
        recent_temps = [
            float(row["skin_temp"])
            for row in history_res.data
            if row.get("skin_temp") and window_start <= str(row.get("date") or "") <= window_end
        ]
        if recent_temps:
            baseline_temp = sum(recent_temps) / len(recent_temps)
            incoming_skin_temp_deviation_c = round(payload.skin_temp - baseline_temp, 2)

    # 4.5 Rebuild PMC first so today's CTL/ATL exist before readiness is computed.
    # Without this, tss_history has no row for today → current_ctl=0 → TSB = -ATL → readiness≈3.
    # Batch backfills pass skip_pmc_recalc=True and rebuild once at the end.
    if not skip_pmc_recalc:
        recalculate_tss_history(athlete_id, db)

    # CTL for the TSS target: the most recent row on or before this date. Rest days (and days with
    # no workout yet) have no tss_history row of their own, and an exact-date lookup would fall
    # through to CTL 0 and the 200 default target.
    ctl_res = (
        db.table("tss_history").select("ctl").eq("athlete_id", athlete_id)
        .lte("date", payload.date.isoformat()).order("date", desc=True).limit(1)
        .maybe_single().execute()
    )
    current_ctl = ctl_res.data["ctl"] if (ctl_res and ctl_res.data) else 0.0
    
    profile_updates = {
        "rhr_baseline": int(round(baseline_rhr)),
        "hrv_baseline": round(baseline_hrv, 1),
        "weekly_tss_target": calculate_weekly_tss_target(current_ctl)
    }
    # The profile's resting HR (a heart-rate zone / TSS anchor) follows the measured
    # 42-day baseline unless the athlete set it ('manual'). Only from real readings
    # (baseline_rhr defaults to 50 without any, which used to overwrite the profile)
    # and only for the newest day (re-processing an old day set the old baseline).
    rhr_rows = [r for r in history_rows if r.get("resting_hr")]
    newest_rhr_day = max((str(r.get("date"))[:10] for r in rhr_rows), default="")
    rhr_readings = len(rhrs)  # plausible readings before today, plus today's if plausible
    if (
        (athlete_res.data if athlete_res else {}).get("resting_hr_source") != "manual"
        and rhr_readings >= MIN_RHR_READINGS
        and payload.date.isoformat() >= newest_rhr_day
    ):
        profile_updates["resting_hr"] = int(round(baseline_rhr))
        profile_updates["resting_hr_source"] = "measured"
    
    # Estimate Threshold HR if missing (using HRR method: 83% intensity)
    if athlete_data.get("max_hr") and not athlete_data.get("threshold_hr"):
        profile_updates["threshold_hr"] = calculate_threshold_hr_est(
            max_hr=athlete_data["max_hr"],
            resting_hr=int(round(baseline_rhr))
        )
        profile_updates["threshold_hr_source"] = "estimated"
    
    db.table("athletes").update(profile_updates).eq("id", athlete_id).execute()
    hr_anchor_filled = "threshold_hr" in profile_updates
    if not athlete_data.get("max_hr") or athlete_data.get("max_hr_source") == "estimated":
        from app.services.hr_anchors import ensure_hr_anchors

        hr_anchor_filled = bool(ensure_hr_anchors(db, athlete_id)) or hr_anchor_filled
    if hr_anchor_filled:
        # An estimated max / threshold HR scores the heart-rate-only workouts that were TSS 0
        # without it (and moves the rest): re-score them and rebuild, off this path.
        from app.services.anchor_history import schedule_hr_rescore

        schedule_hr_rescore(db, athlete_id)
    
    # 5. Fetch ATL Data for Readiness Modeling
    start_date_30d = (payload.date - timedelta(days=30)).isoformat()
    # Only days before this one: "prior day" ATL must not pick up later (or today's) rows when
    # an older day is re-processed.
    atl_res = (
        db.table("tss_history").select("date, atl, ctl").eq("athlete_id", athlete_id)
        .gte("date", start_date_30d).lt("date", payload.date.isoformat())
        .order("date").execute()
    )
    
    prior_day_atl = 0.0
    prior_day_atl_max_30d = 1.0 
    # Form (TSB) for readiness from the same day as the ATL: the day before. current_ctl
    # already includes today's training while the ATL didn't.
    prior_day_ctl = 0.0
    
    if atl_res and atl_res.data:
        atl_rows = [row for row in atl_res.data if row.get("atl") is not None]
        if atl_rows:
            prior_day_atl_max_30d = max(row["atl"] for row in atl_rows) or 1.0
            prior_day_atl = atl_rows[-1]["atl"]
            prior_day_ctl = float(atl_rows[-1].get("ctl") or 0.0)
            
    # 6. Process Sleep Architecture (Aggregated) — strict sleep score (minutes in / out of bed)
    # Sleep need uses baseline + strain/debt impact.
    sleep_need = _sleep_need_after({"sleep_debt_min": prev_debt, "strain_score": prev_strain})
    
    # (The sleep score and debt are computed below from the *merged* values, so the
    # stored score/debt always describe the night that is actually stored.)

    # 7.5 Daily Astraphe AI strain: workouts + all-day heart rate (the athlete's local day)
    _day_start_utc, _day_end_utc = _local_day_window_utc(
        payload.date, int((athlete_data or {}).get("timezone_offset_min") or 0)
    )
    day_workouts_res = (
        db.table("workouts")
        .select(DAY_STRAIN_WORKOUT_COLUMNS)
        .eq("athlete_id", athlete_id)
        .gte("started_at", _day_start_utc)
        .lt("started_at", _day_end_utc)
        .execute()
    )
    day_rows = counted_workouts((day_workouts_res.data if day_workouts_res else None) or [])
    from app.services.day_strain import compute_day_strain_parts

    day_strain_parts = compute_day_strain_parts(db, athlete_id, payload.date, day_rows)
    astraphe_strain_score = day_strain_parts["strain"]

    # Sleep totals built from sleep_periods belong to those periods' source, which
    # _periods_from_best_source already picked. Labelling them with the payload's source
    # (e.g. a reprocess that passes the HRV source) let a stale stored night outrank them.
    sleep_source = str((main_sleep or {}).get("source") or incoming_source)

    final_temp, temp_source = _choose_biometric_metric(
        existing, metric_sources, "skin_temp", payload.skin_temp, incoming_source
    )
    final_spo2, spo2_source = _choose_biometric_metric(
        existing, metric_sources, "spo2_pct", payload.spo2_pct, incoming_source
    )
    final_skin_temp_dev, skin_temp_dev_source = _choose_biometric_metric(
        existing, metric_sources, "skin_temp_deviation_c", incoming_skin_temp_deviation_c, incoming_source
    )
    final_weight, weight_source = _choose_biometric_metric(
        existing, metric_sources, "weight_kg", payload.weight_kg, incoming_source
    )
    final_height, height_source = _choose_biometric_metric(
        existing, metric_sources, "height_cm", payload.height_cm, incoming_source
    )
    final_sleep_duration, sleep_duration_source = _choose_biometric_metric(
        existing, metric_sources, "sleep_duration_min", total_sleep_min, sleep_source
    )
    final_sleep_in_bed, sleep_in_bed_source = _choose_biometric_metric(
        existing, metric_sources, "sleep_in_bed_min", total_in_bed_min, sleep_source
    )
    final_deep, deep_source = _choose_biometric_metric(
        existing, metric_sources, "sleep_deep_pct", agg_deep, sleep_source
    )
    final_rem, rem_source = _choose_biometric_metric(
        existing, metric_sources, "sleep_rem_pct", agg_rem, sleep_source
    )
    final_light, light_source = _choose_biometric_metric(
        existing, metric_sources, "sleep_light_pct", agg_light, sleep_source
    )
    final_awake, awake_source = _choose_biometric_metric(
        existing, metric_sources, "sleep_awake_pct", agg_awake, sleep_source
    )
    incoming_bedtime = main_sleep.get("started_at") if main_sleep else None
    incoming_wakeup = main_sleep.get("ended_at") if main_sleep else None
    final_bedtime, bedtime_source = _choose_biometric_metric(
        existing, metric_sources, "sleep_bedtime", incoming_bedtime, sleep_source
    )
    final_wakeup, wakeup_source = _choose_biometric_metric(
        existing, metric_sources, "sleep_wakeup", incoming_wakeup, sleep_source
    )

    final_in_bed_for_score = int(final_sleep_in_bed or final_sleep_duration or 0)
    final_sleep_for_score = max(0, int(final_sleep_duration or 0))
    if final_awake is not None and final_in_bed_for_score > 0:
        final_awake_min = (_awake_share(final_awake) / 100.0) * final_in_bed_for_score
    else:
        final_awake_min = max(0.0, float(final_in_bed_for_score - final_sleep_for_score))
    # Stage percentages are shares of time asleep (Garmin's sleepTimeSeconds, WHOOP's
    # light + deep + REM). Taken of time in bed they inflated restorative sleep, so a broken
    # night (23% restorative) skipped the under-30% penalty and scored 18 instead of 9.
    final_rem_min = (
        (float(final_rem) / 100.0) * final_sleep_for_score
        if final_rem is not None and final_sleep_for_score > 0
        else 0.0
    )
    final_deep_min = (
        (float(final_deep) / 100.0) * final_sleep_for_score
        if final_deep is not None and final_sleep_for_score > 0
        else 0.0
    )
    # Stage data only counts when it has some deep or REM: 0 / 0 (or none at all) means the
    # device didn't stage the night, not that there was no restorative sleep.
    has_stages = bool((final_rem or 0) > 0 or (final_deep or 0) > 0)
    if final_sleep_duration is None:
        # No night stored for this date (yet): don't score it as 0, which dragged
        # recovery down; keep whatever the row already had.
        sleep_score = existing.get("sleep_score")
        next_night_debt = existing.get("sleep_debt_min")
    else:
        if has_stages:
            sleep_score = compute_sleep_score(
                actual_sleep_min=final_sleep_for_score,
                sleep_need_min=sleep_need,
                rem_min=final_rem_min,
                deep_min=final_deep_min,
                awake_min=final_awake_min,
            )
        else:
            # Backup score for a night without stage architecture (Intervals.icu, or a device
            # night that recorded no deep / REM): a duration curve against tonight's need.
            sleep_score = _compute_sleep_score_without_architecture(
                final_sleep_for_score,
                sleep_need or DEFAULT_BASELINE_SLEEP_MIN,
                final_awake_min,
            )
        # Debt left: the night's shortfall, capped, then paid down by naps. (Naps used to come
        # off before the cap, so after a short night most of a nap vanished into the capped-off
        # part: a 1h 37m nap lowered tonight's need by 14 minutes.)
        night_shortfall = float(np.clip(float(sleep_need) - float(final_sleep_for_score), 0.0, MAX_DEBT_LEFT_MIN))
        next_night_debt = max(0.0, night_shortfall - nap_sleep_min)

    for field, src, value in (
        ("hrv_rmssd", hrv_source, final_hrv),
        ("resting_hr", rhr_source, final_rhr),
        ("skin_temp", temp_source, final_temp),
        ("spo2_pct", spo2_source, final_spo2),
        ("skin_temp_deviation_c", skin_temp_dev_source, final_skin_temp_dev),
        ("weight_kg", weight_source, final_weight),
        ("height_cm", height_source, final_height),
        ("sleep_duration_min", sleep_duration_source, final_sleep_duration),
        ("sleep_in_bed_min", sleep_in_bed_source, final_sleep_in_bed),
        ("sleep_deep_pct", deep_source, final_deep),
        ("sleep_rem_pct", rem_source, final_rem),
        ("sleep_light_pct", light_source, final_light),
        ("sleep_awake_pct", awake_source, final_awake),
        ("sleep_bedtime", bedtime_source, final_bedtime),
        ("sleep_wakeup", wakeup_source, final_wakeup),
    ):
        _set_metric_source(metric_sources, field, src, value)
    metric_sources["sleep_score"] = "astraphe" if has_stages else "astraphe_backup"
    metric_sources["recovery_score"] = "astraphe"
    metric_sources["readiness_score"] = "astraphe"
    metric_sources["strain_score"] = "astraphe"
    final_source = hrv_source or existing.get("hrv_source", incoming_source)

    # 8. Process Recovery (Autonomic Repair)
    # Only recompute when HRV data is present — defaulting to 0.0 produces z_hrv≈-65
    # which collapses the score to near zero and would overwrite a good recovery score
    # from a race-condition where sleep.updated fires before recovery.updated.
    if final_hrv is not None and final_rhr is not None:
        recovery_score = compute_recovery_score(
            hrv_today=final_hrv,
            hrv_avg_30d=hrv_avg_30d,
            hrv_std_30d=hrv_std_30d,
            rhr_today=final_rhr,
            rhr_avg_30d=rhr_avg_30d,
            rhr_std_30d=rhr_std_30d,
            sleep_score=sleep_score,
            prior_day_atl=prior_day_atl,
            prior_day_atl_max_30d=prior_day_atl_max_30d,
        )
    else:
        recovery_score = existing.get("recovery_score")
    
    # 9. Process Readiness (Capacity to Train)
    # 70% recovery + 30% form (TSB); form only when there is no recovery score yet.
    readiness_score = compute_readiness_score(prior_day_ctl - prior_day_atl, recovery_score)
    
    # 10. Save aggregated record to biometrics
    bio_upsert_payload = {
        "athlete_id": athlete_id,
        "date": payload.date.isoformat(),
        "hrv_rmssd": final_hrv,
        "resting_hr": int(round(final_rhr)) if final_rhr is not None else None,
        "weight_kg": final_weight,
        "height_cm": final_height,
        "sleep_duration_min": final_sleep_duration,
        "sleep_in_bed_min": final_sleep_in_bed,
        "sleep_score": sleep_score, # Astraphe AI Score
        "recovery_score": recovery_score, # Astraphe AI Score
        "sleep_need_min": int(round(sleep_need)),
        "sleep_debt_min": int(round(next_night_debt)) if next_night_debt is not None else None,
        "readiness_score": readiness_score,
        "strain_score": astraphe_strain_score,
        "strain_load_cv": day_strain_parts["cv"],
        "strain_load_nm": day_strain_parts["nm"],
        "hrv_source": final_source,
        "metric_sources": metric_sources,
        "sleep_deep_pct": final_deep,
        "sleep_rem_pct": final_rem,
        "sleep_light_pct": final_light,
        "sleep_awake_pct": final_awake,
        "sleep_bedtime": final_bedtime,
        "sleep_wakeup": final_wakeup,
        "skin_temp": final_temp,
        "spo2_pct": final_spo2,
        "skin_temp_deviation_c": final_skin_temp_dev,
        }
    if via_garmin_api:
        bio_upsert_payload["via_garmin_api"] = True
    _upsert_biometrics_sync(db, _full_row_write(bio_upsert_payload, existing), clears=True)

    # The next night's need reads this day's strain and debt: carry a change forward.
    if propagate_forward and (
        existing.get("sleep_debt_min") != bio_upsert_payload["sleep_debt_min"]
        or existing.get("strain_score") != bio_upsert_payload["strain_score"]
    ):
        _propagate_sleep_forward_sync(
            db, athlete_id, payload.date, int((athlete_data or {}).get("timezone_offset_min") or 0)
        )
    return bio_upsert_payload


def _full_row_write(row: dict[str, Any], existing: dict[str, Any]) -> dict[str, Any]:
    """What the full recompute writes: every field with a value, plus an explicit null for
    each field it computed as empty that the stored row (read under the day lock) still
    had, so a value that no longer applies is cleared. An empty field that was empty when
    read is left out: a partial writer that doesn't take the day lock (a weigh-in, say)
    may have filled it since, and the merge keeps that."""
    return {k: v for k, v in row.items() if v is not None or existing.get(k) is not None}


def _sleep_need_after(prev_row: dict[str, Any] | None) -> int:
    """Tonight's sleep need from the previous day's stored strain and sleep debt."""
    prev = prev_row or {}
    return compute_sleep_need(
        baseline_min=DEFAULT_BASELINE_SLEEP_MIN,
        strain_score=int(prev.get("strain_score") or 0),
        current_debt_min=float(prev.get("sleep_debt_min") or 0.0) * SLEEP_DEBT_DECAY_RATE,
    )


def _biometrics_row_to_payload(b: dict[str, Any]) -> DailyBiometrics:
    """Re-run payload for a stored biometrics row: the night comes from sleep_periods / the row."""
    def _f(key: str) -> float | None:
        return float(b[key]) if b.get(key) is not None else None

    return DailyBiometrics(
        date=b["date"],
        source=b.get("hrv_source") or "whoop",
        hrv_rmssd=_f("hrv_rmssd"),
        resting_hr=b.get("resting_hr"),
        weight_kg=_f("weight_kg"),
        height_cm=_f("height_cm"),
        sleep_duration_min=None,
        sleep_score=b.get("sleep_score"),
        sleep_deep_pct=_f("sleep_deep_pct"),
        sleep_rem_pct=_f("sleep_rem_pct"),
        sleep_light_pct=_f("sleep_light_pct"),
        sleep_awake_pct=_f("sleep_awake_pct"),
        sleep_bedtime=None,
        sleep_wakeup=None,
        skin_temp=_f("skin_temp"),
        spo2_pct=_f("spo2_pct"),
        skin_temp_deviation_c=_f("skin_temp_deviation_c"),
        recovery_score=b.get("recovery_score"),
    )


def _propagate_sleep_forward_sync(
    db: Any,
    athlete_id: str,
    day: date,
    offset_min: int | None,
    *,
    through: date | None = None,
    max_days: int = SLEEP_FORWARD_MAX_DAYS,
) -> int:
    """
    After ``day``'s strain or sleep debt changed (a late workout upload, a corrected night),
    re-run each following night whose stored sleep need no longer matches the need implied by
    the day before it, up to athlete-local today and at most ``max_days`` past ``through``
    (default ``day``). Stops at the first night past ``through`` that is already up to date,
    since nothing after it can change. Re-runs never propagate themselves (no recursion).
    Returns the number of nights re-run.
    """
    through = through or day
    today = (datetime.now(timezone.utc) + timedelta(minutes=offset_min or 0)).date()
    last = min(today, through + timedelta(days=max_days))
    if last <= day:
        return 0
    # One row per day: read a year at a time to stay under PostgREST's 1000-row cap.
    rows: list[dict[str, Any]] = []
    chunk_start = day
    while chunk_start <= last:
        chunk_end = min(last, chunk_start + timedelta(days=365))
        res = (
            db.table("biometrics").select("*").eq("athlete_id", athlete_id)
            .gte("date", chunk_start.isoformat()).lte("date", chunk_end.isoformat()).order("date").execute()
        )
        data = res.data if res else None
        rows.extend(data if isinstance(data, list) else [])
        chunk_start = chunk_end + timedelta(days=1)
    by_date = {str(r.get("date"))[:10]: r for r in rows if isinstance(r, dict) and r.get("date")}
    prev = by_date.get(day.isoformat())
    rerun = 0
    d = day + timedelta(days=1)
    while d <= last:
        row = by_date.get(d.isoformat())
        if row is None:
            if d > through:
                break  # no row: the next night's need doesn't depend on the changed day
            prev = None
        elif row.get("sleep_need_min") is not None and int(row["sleep_need_min"]) == _sleep_need_after(prev):
            if d > through:
                break
            prev = row
        else:
            new = _process_and_save_biometrics(
                _biometrics_row_to_payload(row), athlete_id, db, skip_pmc_recalc=True, propagate_forward=False
            )
            prev = {**row, **(new or {})}
            rerun += 1
        d += timedelta(days=1)
    if rerun:
        from app.core.body_cache import bump_body_cache_sync

        bump_body_cache_sync(athlete_id)
    return rerun


def _workout_row_to_payload(row: dict) -> WorkoutPayload:
    """Build a WorkoutPayload from a stored workouts row for TSS/strain recomputation."""
    return WorkoutPayload(
        source=row.get("source") or "manual",
        external_id=row.get("external_id"),
        strava_activity_id=row.get("strava_activity_id"),
        sport=row.get("sport") or "other",
        started_at=row["started_at"],
        ended_at=row.get("ended_at"),
        duration_seconds=row.get("duration_seconds"),
        distance_m=row.get("distance_m"),
        avg_power_w=row.get("avg_power_w"),
        norm_power_w=row.get("norm_power_w"),
        avg_hr=row.get("avg_hr"),
        max_hr=row.get("max_hr"),
        avg_pace_sec_km=row.get("avg_pace_sec_km"),
        tss=None,
        title=row.get("title"),
        hr_zone_0_pct=row.get("hr_zone_0_pct"),
        hr_zone_1_pct=row.get("hr_zone_1_pct"),
        hr_zone_2_pct=row.get("hr_zone_2_pct"),
        hr_zone_3_pct=row.get("hr_zone_3_pct"),
        hr_zone_4_pct=row.get("hr_zone_4_pct"),
        hr_zone_5_pct=row.get("hr_zone_5_pct"),
    )


# The workouts columns ``_workout_row_to_payload`` reads: a recompute reads only these, not
# the row's raw provider payload / intervals / splits JSON.
_RECOMPUTE_WORKOUT_COLUMNS = (
    "id,source,external_id,strava_activity_id,sport,started_at,ended_at,duration_seconds,"
    "distance_m,avg_power_w,norm_power_w,avg_hr,max_hr,avg_pace_sec_km,title,tss,"
    "hr_zone_0_pct,hr_zone_1_pct,hr_zone_2_pct,hr_zone_3_pct,hr_zone_4_pct,hr_zone_5_pct"
)
# Rows still to score: TSS never written, or TSS 0 on a row with something TSS can come from
# (power, pace or heart-rate zones; see process_and_save_workout's branches) or with no strain
# yet. A TSS-0 row with none of them (a lift, mobility, no heart rate, strain stored) scores the
# same again whatever the anchors, and re-scoring it on every sync was ~8 round trips per such
# workout, forever.
_RECOMPUTE_TSS_FILTER = (
    "tss.is.null,and(tss.eq.0,or("
    "strain_score.is.null,norm_power_w.not.is.null,avg_power_w.not.is.null,avg_pace_sec_km.not.is.null,"
    "hr_zone_0_pct.neq.0,hr_zone_1_pct.not.is.null,hr_zone_2_pct.not.is.null,"
    "hr_zone_3_pct.not.is.null,hr_zone_4_pct.not.is.null,hr_zone_5_pct.not.is.null))"
)


async def recompute_workout_tss_for_athlete(athlete_id: str, db) -> int:
    """Recompute TSS/strain for workouts missing tss. Returns count updated.

    process_and_save_workout() always writes a numeric "tss" (0.0 when nothing scores, never
    NULL), so 0 counts as missing too: but only on rows that hold power, pace or heart-rate
    zones, the only inputs that can score above 0, or that have no strain yet
    (``_RECOMPUTE_TSS_FILTER``)."""
    rows = await asyncio.to_thread(
        fetch_rows_newest_first,
        lambda: db.table("workouts")
        .select(_RECOMPUTE_WORKOUT_COLUMNS)
        .eq("athlete_id", athlete_id)
        .or_(_RECOMPUTE_TSS_FILTER),
        "started_at",
    )
    rows = [row for row in rows if not row.get("tss")]
    if not rows:
        return 0
    # One athlete: read the scoring profile and anchor history once, not per workout.
    from app.services.anchor_history import load_history

    athlete = await asyncio.to_thread(_fetch_athlete_for_workout_sync, db, athlete_id)
    history = await asyncio.to_thread(load_history, db, athlete_id)
    updated = 0
    for row in rows:
        await process_and_save_workout(
            _workout_row_to_payload(row),
            athlete_id,
            db,
            skip_tss_recalc=True,
            recompute=True,
            athlete=athlete,
            anchor_history=history,
        )
        updated += 1
    return updated


async def reprocess_athlete_metrics(athlete_id: str, db) -> dict[str, int]:
    """Rebuild one athlete's derived metrics, in dependency order:
    workout TSS / strain -> PMC (CTL/ATL/TSB) -> each day's sleep, recovery and readiness
    (which read the PMC) -> daily strain.

    (The PMC used to be rebuilt last, so every readiness / recovery value was computed against
    the old TSS and stayed wrong until a second pass.)"""
    # Heart-rate anchors first, so workouts are scored with an estimated max HR when the athlete
    # never set one (otherwise every HR-scored workout is TSS 0).
    from app.services.hr_anchors import ensure_hr_anchors

    await asyncio.to_thread(ensure_hr_anchors, db, athlete_id)
    workouts_res = SimpleNamespace(data=await asyncio.to_thread(
        _fetch_all_rows,
        lambda: db.table("workouts").select("*").eq("athlete_id", athlete_id).order("started_at"),
    ))
    workout_count = 0
    for row in workouts_res.data or []:
        await process_and_save_workout(
            _workout_row_to_payload(row),
            athlete_id,
            db,
            skip_tss_recalc=True,
            skip_daily_strain_refresh=True,
            recompute=True,
        )
        workout_count += 1

    await asyncio.to_thread(recalculate_tss_history, athlete_id, db)

    biometrics_res = SimpleNamespace(data=await asyncio.to_thread(
        _fetch_all_rows,
        lambda: db.table("biometrics").select("*").eq("athlete_id", athlete_id).order("date"),
    ))

    def _reprocess_biometrics() -> int:
        bio_count = 0
        for b in biometrics_res.data or []:
            payload = _biometrics_row_to_payload(b)
            # Days run oldest first, so each reads the day before's fresh strain / debt.
            process_and_save_biometrics(payload, athlete_id, db, skip_pmc_recalc=True, propagate_forward=False)
            bio_count += 1
        return bio_count

    # One worker thread for the whole pass (in order), not the event loop; on the long-work
    # pool so it doesn't hold a default-pool thread short DB calls need.
    from app.core.executors import run_long_blocking

    bio_count = await run_long_blocking(_reprocess_biometrics)

    await asyncio.to_thread(
        lambda: refresh_all_daily_strain_sync(db, athlete_id, propagate_forward=False)
    )
    return {"workouts": workout_count, "biometrics": bio_count}

