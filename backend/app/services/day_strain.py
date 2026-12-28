"""
Day strain: the day's cardiovascular load (workouts plus everything else) plus the
workouts' neuromuscular load.

Strain used to come only from workouts' heart-rate zones, so a day of walking, stairs
or a physical job scored 0 for anyone without a wearable that reports its own day
strain. With the all-day heart rate series (heart_rate_series), the minutes outside
workouts count too:

    zone_minutes = workouts' zone minutes
                 + all-day minutes at or above REST_FLOOR_FRACTION of max HR, outside
                   every workout window, by the athlete's zones
    cv = cardiovascular_load(zone_minutes)
    nm = sum of the workouts' neuromuscular_load (sport x minutes x session RPE)
    strain = strain_from_loads(cv, nm)                   # same 0-100 saturating scale

The floor matters: every zone model starts Z1 at 0 bpm with a 0.5 coefficient, so a
day of resting heart rate (~1,400 Z1 minutes) would otherwise score near 100. Half of
max HR is the usual bottom of the easiest training zone and the same "counts as rest"
line the Heart rate screen uses. On 40 days of real data it added +3 to +10 to typical
training days, 0-3 to rest days, and +24 to a 200-active-minute day.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from datetime import date, datetime, timedelta, timezone
from typing import Any

from app.services.algorithms import (
    cardiovascular_load,
    neuromuscular_load,
    strain_from_loads,
    workout_strain_fields,
)

REST_FLOOR_FRACTION = 0.5


def _parse_ts(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:  # expected: unparseable timestamp reads as missing
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _workout_seconds(row: dict[str, Any]) -> float:
    # Same resolution as GET /v1/workouts (explicit duration fields, then end - start).
    from app.services.processing import _workout_duration_seconds_from_row

    return float(_workout_duration_seconds_from_row(row))


DUPLICATE_START_TOLERANCE_S = 120
DUPLICATE_DURATION_TOLERANCE = 0.10
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def drop_cross_source_duplicates(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Drop a workout that another source also recorded: same sport, a different source,
    starting within 2 minutes of a kept workout and lasting within 10% of it. The
    higher-priority source (processing.SOURCE_PRIORITY) is kept. A guard for sums (TSS,
    day strain) in case ingest stored the same session twice; same-source rows are never
    merged (two real back-to-back sessions). Rows keep their original order.

    Rows are visited in source-priority order and each is compared only against rows
    already kept. Each row's start and duration are parsed once, and kept rows are
    indexed per sport by start time so only those within the start tolerance are
    checked: a bisect lookup instead of a scan of every kept row. (Inserts into the
    per-sport lists are memmoves, which are cheap even for years of history.)
    """
    if len(rows) < 2:
        return list(rows)
    # Resolved once per call (processing imports this module lazily; avoid a cycle).
    from app.services.processing import SOURCE_PRIORITY, _workout_duration_seconds_from_row

    rank_of = {s: i for i, s in reversed(list(enumerate(SOURCE_PRIORITY)))}
    unknown = len(SOURCE_PRIORITY)
    ranks = [rank_of.get(str(r.get("source") or "manual"), unknown) for r in rows]
    order = sorted(range(len(rows)), key=ranks.__getitem__)
    window = timedelta(seconds=DUPLICATE_START_TOLERANCE_S)
    # sport -> (sorted kept start times, parallel (source, duration) entries)
    index: dict[str, tuple[list[timedelta], list[tuple[Any, float]]]] = {}
    keep: set[int] = set()
    for i in order:
        w = rows[i]
        source = w.get("source")
        start_dt = _parse_ts(w.get("started_at"))
        if not source or start_dt is None:
            # Can never match, nor be matched: keep without indexing.
            keep.add(i)
            continue
        # UTC instant as an offset from a fixed epoch: a timedelta never overflows
        # +/- the window, even for dates at datetime.min/max with any UTC offset.
        start = start_dt - _EPOCH
        dur = float(_workout_duration_seconds_from_row(w))
        sport = str(w.get("sport") or "").lower()
        bucket = index.get(sport)
        if bucket is None:
            bucket = index[sport] = ([], [])
        starts, entries = bucket
        lo = bisect_left(starts, start - window)
        hi = bisect_right(starts, start + window)
        duplicate = False
        for j in range(lo, hi):
            o_source, o_dur = entries[j]
            if o_source == source:
                continue
            longest = max(dur, o_dur)
            if longest > 0 and abs(dur - o_dur) / longest <= DUPLICATE_DURATION_TOLERANCE:
                duplicate = True
                break
        if not duplicate:
            keep.add(i)
            pos = bisect_right(starts, start)
            starts.insert(pos, start)
            entries.insert(pos, (source, dur))
    return [r for i, r in enumerate(rows) if i in keep]


def workout_zone_minutes(rows: list[dict[str, Any]]) -> dict[int, float]:
    """Zone minutes from workouts' stored zone percentages."""
    out = {z: 0.0 for z in range(1, 6)}
    for w in rows:
        dur_min = _workout_seconds(w) / 60.0
        if not dur_min:
            continue
        for z in range(1, 6):
            out[z] += (float(w.get(f"hr_zone_{z}_pct") or 0) / 100.0) * dur_min
    return out


def _row_zone_pcts(row: dict[str, Any]) -> dict[int, Any] | None:
    zones = {z: row.get(f"hr_zone_{z}_pct") for z in range(1, 6)}
    return {z: v for z, v in zones.items() if v is not None} or None


def workout_nm_load(row: dict[str, Any]) -> float:
    """One workout's neuromuscular load, recomputed from its sport, duration, RPE and zones
    (so it can't go stale after an edit; equals the stored strain_load_nm)."""
    return neuromuscular_load(row.get("sport"), _workout_seconds(row) / 60.0, row.get("rpe"), _row_zone_pcts(row))


def workout_row_strain_fields(row: dict[str, Any]) -> dict[str, Any]:
    """strain_load_cv / strain_load_nm / strain_score recomputed from a stored workout row."""
    return workout_strain_fields(row.get("sport"), _workout_seconds(row), _row_zone_pcts(row), row.get("rpe"))


def workouts_nm_load(rows: list[dict[str, Any]]) -> float:
    return float(sum(workout_nm_load(w) for w in rows))


def workouts_strain_parts(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Strain from workouts alone (no all-day heart rate), with its two loads."""
    rows = drop_cross_source_duplicates(rows)
    cv = cardiovascular_load(workout_zone_minutes(rows))
    nm = workouts_nm_load(rows)
    return {"strain": strain_from_loads(cv, nm), "cv": round(cv, 2), "nm": round(nm, 2)}


def _workout_spans(rows: list[dict[str, Any]]) -> list[tuple[datetime, datetime]]:
    spans = []
    for w in rows:
        s = _parse_ts(w.get("started_at"))
        if s is None:
            continue
        e = _parse_ts(w.get("ended_at")) or s + timedelta(seconds=_workout_seconds(w))
        if e > s:
            spans.append((s, e))
    return spans


def all_day_zone_minutes(
    samples: list[tuple[datetime, int]],
    workout_rows: list[dict[str, Any]],
    zones: list[Any],
    max_hr: int | None,
) -> dict[int, float]:
    """
    Zone minutes of the all-day series outside workouts, at or above the rest floor.
    ``zones``: HRZone-like objects (zone, min_bpm, max_bpm). Pure.
    """
    out = {z: 0.0 for z in range(1, 6)}
    if not samples or not max_hr or not zones:
        return out
    from app.services.hr_activity_detection import _sample_weights

    floor = REST_FLOOR_FRACTION * float(max_hr)
    spans = _workout_spans(workout_rows)
    ordered = sorted(zones, key=lambda z: z.min_bpm)
    for (ts, bpm), sec in zip(samples, _sample_weights(samples)):
        if bpm < floor or any(s <= ts < e for s, e in spans):
            continue
        zone = ordered[0].zone
        for z in ordered:
            if bpm >= z.min_bpm:
                zone = z.zone
        if 1 <= zone <= 5:
            out[zone] += sec / 60.0
    return out


def day_strain(
    workout_rows: list[dict[str, Any]],
    samples: list[tuple[datetime, int]],
    zones: list[Any],
    max_hr: int | None,
) -> dict[str, Any]:
    """Pure: the day's strain plus its parts (for the API / UI).

    ``cv`` is the heart-rate load (workout zones + all-day minutes), ``nm`` the workouts'
    neuromuscular load; ``strain`` = strain_from_loads(cv, nm).
    """
    workout_rows = drop_cross_source_duplicates(workout_rows)
    wz = workout_zone_minutes(workout_rows)
    az = all_day_zone_minutes(samples, workout_rows, zones, max_hr)
    total = {z: wz[z] + az[z] for z in range(1, 6)}
    cv = cardiovascular_load(total)
    nm = workouts_nm_load(workout_rows)
    return {
        "strain": strain_from_loads(cv, nm),
        "workouts_strain": strain_from_loads(cardiovascular_load(wz), nm),
        "all_day_minutes": round(sum(az.values()), 1),
        "cv": round(cv, 2),
        "nm": round(nm, 2),
    }


def compute_day_strain(db: Any, athlete_id: str, day: date, workout_rows: list[dict[str, Any]]) -> int:
    """The athlete's strain for their local ``day`` (workout rows already fetched)."""
    return compute_day_strain_parts(db, athlete_id, day, workout_rows)["strain"]


_UNSET: Any = object()


def compute_day_strain_parts(
    db: Any,
    athlete_id: str,
    day: date,
    workout_rows: list[dict[str, Any]],
    *,
    series: Any = _UNSET,
    athlete: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """{strain, cv, nm} for the athlete's local ``day``: what biometrics stores.

    Bulk callers may pass the day's prefetched ``series`` (``load_series`` result, None
    for no series) and the ``athlete`` row (``select("*")``) to skip those reads.
    """
    from app.services.heart_rate_series import drop_flatlines, load_series
    from app.services.hr_anchors import estimated_max_hr
    from app.services.hr_zones import get_athlete_zones

    if series is _UNSET:
        series = load_series(db, athlete_id, day)
    if series is None or not series.samples:
        return workouts_strain_parts(workout_rows)
    if athlete is None:
        res = db.table("athletes").select("*").eq("id", athlete_id).maybe_single().execute()
        athlete = (res.data if res else None) or {}
    max_hr = athlete.get("max_hr") or estimated_max_hr(athlete.get("date_of_birth"), None, day)
    # Garmin's carried-forward values (no sensor signal) aren't activity.
    samples = drop_flatlines(series.samples)
    return day_strain(workout_rows, samples, get_athlete_zones(athlete), max_hr)
