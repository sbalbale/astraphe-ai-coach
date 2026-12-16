"""
TSS for a stored workout row, the same way ingest scores a workout
(``processing.process_and_save_workout``): power (NP / FTP) for bikes, rTSS from pace for runs,
heart-rate TSS from the time-in-zone split, then plain average-power TSS for rows.
No sport multipliers.

Used when a workout is edited (app PATCH, coach ``update_workout``), so changing the duration,
power or heart-rate zones re-scores the workout instead of keeping the TSS from ingest.
"""
from __future__ import annotations

import logging
from typing import Any

from app.services.algorithms import compute_hrss_from_zones, compute_trss_pace, compute_tss_power
from app.services.anchor_history import anchors_on, load_history, local_day
from app.services.processing import (
    _fetch_athlete_for_workout_sync,
    _parse_pace_to_sec_per_km,
    _sport_for_db,
    workout_ftp,
)

logger = logging.getLogger(__name__)

# Editing any of these can change a workout's TSS.
TSS_SCORING_COLUMNS = frozenset(
    {"sport", "duration_seconds", "started_at", "avg_power_w", "norm_power_w", "avg_pace_sec_km"}
    | {f"hr_zone_{z}_pct" for z in range(0, 6)}
)


def _num(v: Any) -> float | None:
    try:
        n = float(v)
    except (TypeError, ValueError):  # expected: non-numeric reads as missing
        return None
    return n


def compute_workout_tss(
    row: dict[str, Any],
    athlete: dict[str, Any],
    history: list[dict[str, Any]] | None = None,
) -> float:
    """TSS of ``row`` (a ``workouts`` row) for ``athlete`` (its ``athletes`` row), with the FTP /
    threshold pace in effect on the workout's date (``history``: anchor history rows).
    0.0 when nothing scores it."""
    sport = _sport_for_db(str(row.get("sport") or ""))
    duration = _num(row.get("duration_seconds"))
    duration = int(duration) if duration and duration > 0 else 0
    started = row.get("started_at")

    anchors = (
        anchors_on(history or [], local_day(started, athlete.get("timezone_offset_min")), athlete)
        if started
        else {k: athlete.get(k) for k in ("ftp_watts", "threshold_pace", "measurement_units")}
    )
    ftp = workout_ftp(row.get("ftp_at_time"), anchors.get("ftp_watts"))
    threshold_pace = _parse_pace_to_sec_per_km(anchors.get("threshold_pace"), anchors.get("measurement_units"))

    # Zone 0 counts as zone 1, as at ingest.
    z0 = int(_num(row.get("hr_zone_0_pct")) or 0)
    z1 = row.get("hr_zone_1_pct")
    zones = {
        1: None if (z1 is None and z0 == 0) else int(_num(z1) or 0) + z0,
        **{z: row.get(f"hr_zone_{z}_pct") for z in range(2, 6)},
    }
    has_zones = any(v is not None for v in zones.values())

    np_w = _num(row.get("norm_power_w"))
    avg_w = _num(row.get("avg_power_w"))
    pace = _num(row.get("avg_pace_sec_km"))

    if sport == "bike" and np_w and ftp:
        return compute_tss_power(duration, np_w, ftp)
    if sport == "run" and duration and pace and threshold_pace > 0:
        return compute_trss_pace(
            duration_sec=duration, avg_pace_sec_km=float(pace), threshold_pace_sec_km=float(threshold_pace)
        )
    if has_zones and duration:
        zone_minutes = {k: (float(_num(v) or 0.0) / 100.0) * (duration / 60.0) for k, v in zones.items()}
        return compute_hrss_from_zones(
            zone_minutes=zone_minutes,
            max_hr=int(athlete.get("max_hr") or row.get("max_hr") or 0),
            resting_hr=int(athlete.get("resting_hr") or 0),
            threshold_hr=int(athlete.get("threshold_hr") or 0),
            sport=sport,
            gender=str(athlete.get("gender") or "male"),
            threshold_hr_source=athlete.get("threshold_hr_source"),
            hr_zone_method=athlete.get("hr_zone_method"),
        )
    if sport == "row" and avg_w and duration and ftp:
        return compute_tss_power(duration, int(avg_w), ftp)
    return 0.0


def recomputed_tss_for_edit(db: Any, athlete_id: str, existing: dict[str, Any], update: dict[str, Any]) -> float | None:
    """The TSS to save with ``update`` (an edit of ``existing``), or None to leave the stored
    value. Only when a scoring input changed and the edit doesn't set ``tss`` itself. Like
    ingest, a TSS the row can't derive (0) never replaces a stored one."""
    if "tss" in update or not (TSS_SCORING_COLUMNS & update.keys()):
        return None
    try:
        athlete = _fetch_athlete_for_workout_sync(db, athlete_id)
        history = load_history(db, athlete_id)
        tss = compute_workout_tss({**existing, **update}, athlete, history)
    except Exception as e:  # noqa: BLE001 - the edit itself still saves
        logger.warning("workout TSS recompute failed athlete=%s: %r", athlete_id, e, exc_info=True)
        return None
    if not tss and existing.get("tss"):
        return None
    return round(float(tss), 2)
