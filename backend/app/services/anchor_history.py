"""
Dated history of the anchors workout TSS is scored with: FTP, threshold pace and the units that
pace is written in (table athlete_anchor_history).

A workout is scored with the values in effect on its (athlete-local) date. With no history row
for that date the athlete's profile values apply. Changing an anchor records a row from that day
and re-scores only the workouts from that day on.

The heart-rate anchors (max / resting / threshold HR and the zone method) aren't dated: every
heart-rate-scored workout and every day's all-day heart-rate strain use the profile's current
values. Changing one re-scores those workouts across the whole history and rebuilds the PMC and
daily strain (``schedule_hr_rescore``), so the numbers match what a reprocess would give.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from datetime import date, datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

ANCHOR_FIELDS = ("ftp_watts", "threshold_pace", "measurement_units")
# Profile columns heart-rate TSS (compute_hrss_from_zones) and all-day strain zones read.
HR_ANCHOR_FIELDS = ("max_hr", "resting_hr", "threshold_hr", "hr_zone_method")


def hr_anchors_changed(before: dict[str, Any] | None, after: dict[str, Any] | None) -> bool:
    """Whether any heart-rate anchor differs between two profile snapshots."""
    before, after = before or {}, after or {}
    return any(before.get(k) != after.get(k) for k in HR_ANCHOR_FIELDS)


def load_history(db: Any, athlete_id: str) -> list[dict[str, Any]]:
    """The athlete's anchor rows, oldest first ([] if none or on error)."""
    try:
        res = (
            db.table("athlete_anchor_history")
            .select("effective_from,ftp_watts,threshold_pace,measurement_units")
            .eq("athlete_id", athlete_id)
            .order("effective_from")
            .execute()
        )
        return list(res.data or [])
    except Exception as exc:  # the profile still applies
        logger.warning("anchor history read failed athlete=%s: %s", athlete_id, exc)
        return []


def anchors_on(history: list[dict[str, Any]], day: date | str, profile: dict[str, Any]) -> dict[str, Any]:
    """FTP / threshold pace / units in effect on ``day``: the latest history row on or before
    it, else the profile."""
    d = day.isoformat() if isinstance(day, date) else str(day)[:10]
    row = None
    for h in history:
        if str(h.get("effective_from"))[:10] <= d:
            row = h
        else:
            break
    src = row if row is not None else profile
    return {k: src.get(k) for k in ANCHOR_FIELDS}


def local_day(started_at: Any, offset_min: int | None) -> date:
    """The athlete-local calendar date of a workout start (ISO string or datetime)."""
    if isinstance(started_at, str):
        started_at = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=timezone.utc)
    return (started_at.astimezone(timezone.utc) + timedelta(minutes=int(offset_min or 0))).date()


def record_change(db: Any, athlete_id: str, values: dict[str, Any], effective_from: date, source: str = "manual") -> None:
    """Record the anchors in effect from ``effective_from`` (one row per day; a later change the
    same day replaces it)."""
    row = {"athlete_id": athlete_id, "effective_from": effective_from.isoformat(), "source": source}
    row.update({k: values.get(k) for k in ANCHOR_FIELDS})
    db.table("athlete_anchor_history").upsert(row, on_conflict="athlete_id,effective_from").execute()


def rescore_tss(
    db: Any, athlete_id: str, since: date | None = None, apply: bool = True, hr: bool = False
) -> list[tuple[str, float, float]]:
    """Re-score power- and pace-based workout TSS with the anchors in effect on each workout's
    date (the same branches and order as process_and_save_workout). Returns
    [(workout_id, old_tss, new_tss)] for workouts whose TSS changes; writes them when ``apply``.
    Callers rebuild the PMC afterwards.

    ``hr``: re-score only the workouts process_and_save_workout scores from heart-rate zones
    (no power / pace TSS for them), with the profile's current heart-rate anchors. A TSS the
    athlete edited by hand is kept, and a zero result (anchors that can't score) never
    replaces a stored TSS."""
    from app.services.algorithms import compute_hrss_from_zones, compute_trss_pace, compute_tss_power
    from app.services.processing import _fetch_all_rows, _parse_pace_to_sec_per_km, _sport_for_db, normalize_sport, workout_ftp

    cols = "ftp_watts,threshold_pace,measurement_units,timezone_offset_min"
    if hr:
        cols += ",max_hr,resting_hr,threshold_hr,threshold_hr_source,hr_zone_method,gender"
    profile = (
        db.table("athletes")
        .select(cols)
        .eq("id", athlete_id)
        .maybe_single()
        .execute()
    )
    profile = (profile.data if profile else None) or {}
    history = load_history(db, athlete_id)
    offset = profile.get("timezone_offset_min")

    def query():
        q = (
            db.table("workouts")
            .select(
                "id,sport,started_at,duration_seconds,norm_power_w,avg_power_w,avg_pace_sec_km,tss,"
                "hr_zone_1_pct,hr_zone_2_pct,hr_zone_3_pct,hr_zone_4_pct,hr_zone_5_pct"
                + (",hr_zone_0_pct,max_hr,user_edited_fields" if hr else "")
            )
            .eq("athlete_id", athlete_id)
        )
        if since is not None:
            q = q.gte("started_at", (datetime.combine(since, datetime.min.time(), timezone.utc) - timedelta(days=1)).isoformat())
        return q.order("started_at")

    changes: list[tuple[str, float, float]] = []
    for r in _fetch_all_rows(query):
        day = local_day(r["started_at"], offset)
        if since is not None and day < since:
            continue
        a = anchors_on(history, day, profile)
        ftp = workout_ftp(None, a.get("ftp_watts"))
        thr = _parse_pace_to_sec_per_km(a.get("threshold_pace"), a.get("measurement_units"))
        secs = r.get("duration_seconds") or 0
        new = None
        zones = _row_hr_zones(r)
        if secs and r.get("sport") == "bike" and (r.get("norm_power_w") or 0) > 0 and ftp:
            if not hr:
                new = compute_tss_power(secs, r["norm_power_w"], ftp)
        elif secs and r.get("sport") == "run" and (r.get("avg_pace_sec_km") or 0) > 0 and thr > 0:
            if not hr:
                new = compute_trss_pace(duration_sec=secs, avg_pace_sec_km=float(r["avg_pace_sec_km"]), threshold_pace_sec_km=thr)
        elif hr and secs and any(v is not None for v in zones.values()):
            if "tss" in (r.get("user_edited_fields") or []):
                continue
            new = compute_hrss_from_zones(
                zone_minutes={k: (float(v or 0.0) / 100.0) * (secs / 60.0) for k, v in zones.items()},
                max_hr=int(profile.get("max_hr") or r.get("max_hr") or 0),
                resting_hr=int(profile.get("resting_hr") or 0),
                threshold_hr=int(profile.get("threshold_hr") or 0),
                sport=_sport_for_db(normalize_sport(r.get("sport") or "other")),
                gender=str(profile.get("gender") or "male"),
                threshold_hr_source=profile.get("threshold_hr_source"),
                hr_zone_method=profile.get("hr_zone_method"),
            )
            if not new:
                continue
        elif hr:
            continue
        elif (
            secs and r.get("sport") == "row" and (r.get("avg_power_w") or 0) > 0 and ftp
            and not any(r.get(f"hr_zone_{i}_pct") is not None for i in range(1, 6))
        ):
            new = compute_tss_power(secs, int(r["avg_power_w"]), ftp)
        if new is None:
            continue
        new = round(float(new), 2)
        old = float(r.get("tss") or 0)
        if abs(old - new) >= 0.01:
            changes.append((r["id"], old, new))
    if apply:
        for wid, _old, new in changes:
            db.table("workouts").update({"tss": new}).eq("id", wid).execute()
    return changes


def _row_hr_zones(r: dict[str, Any]) -> dict[int, Any]:
    """A workout row's zone percents as process_and_save_workout reads them (zone 0 folded into
    zone 1)."""
    z0 = int(r.get("hr_zone_0_pct") or 0)
    z1 = r.get("hr_zone_1_pct")
    zones: dict[int, Any] = {1: None if (z1 is None and z0 == 0) else int(z1 or 0) + z0}
    zones.update({i: r.get(f"hr_zone_{i}_pct") for i in range(2, 6)})
    return zones


def rescore_and_rebuild(db: Any, athlete_id: str, since: date | None = None) -> int:
    """Re-score from ``since`` and rebuild the PMC. Returns workouts changed.

    Daily strain is left alone: it comes from heart-rate zone minutes and sport x RPE x
    minutes (app.services.day_strain), never from FTP, threshold pace or TSS, so an anchor
    change can't move it. (It used to refresh every day's strain, ~5 queries a day.)
    """
    from app.services.processing import recalculate_tss_history

    changes = rescore_tss(db, athlete_id, since=since, apply=True)
    if changes:
        recalculate_tss_history(athlete_id, db)
    return len(changes)


def rescore_hr_and_rebuild(db: Any, athlete_id: str) -> int:
    """After a heart-rate anchor change: re-score heart-rate-based workout TSS, rebuild the PMC
    when any changed, and refresh daily strain (its all-day heart-rate part reads the zones and
    max HR, so it moves even when no workout TSS does). Returns workouts changed."""
    from app.services.processing import recalculate_tss_history, refresh_all_daily_strain_sync

    changes = rescore_tss(db, athlete_id, hr=True, apply=True)
    if changes:
        recalculate_tss_history(athlete_id, db)
    refresh_all_daily_strain_sync(db, athlete_id)
    logger.info("hr anchor rescore athlete=%s workouts_changed=%d", athlete_id, len(changes))
    return len(changes)


# One heart-rate re-score per athlete at a time (per process). A change that lands while one
# runs marks it to run again, so the last values always win.
_hr_lock = threading.Lock()
_hr_running: set[str] = set()
_hr_rerun: set[str] = set()


def _claim_hr_rescore(athlete_id: str) -> bool:
    with _hr_lock:
        if athlete_id in _hr_running:
            _hr_rerun.add(athlete_id)
            return False
        _hr_running.add(athlete_id)
        return True


def _run_hr_rescore(db: Any, athlete_id: str) -> None:
    """Re-score until no change arrived meanwhile; releases the claim. Never raises."""
    try:
        while True:
            try:
                rescore_hr_and_rebuild(db, athlete_id)
            except Exception as exc:  # noqa: BLE001 - background job: log, the next change retries
                logger.exception("hr anchor rescore failed athlete=%s: %s", athlete_id, exc)
            with _hr_lock:
                if athlete_id not in _hr_rerun:
                    return
                _hr_rerun.discard(athlete_id)
    finally:
        with _hr_lock:
            _hr_running.discard(athlete_id)
            _hr_rerun.discard(athlete_id)


def schedule_hr_rescore(db: Any, athlete_id: str) -> bool:
    """Run ``rescore_hr_and_rebuild`` off the caller's path, then clear the athlete's cached
    views: a background task when called from the event loop, else a daemon thread. Returns
    False when one is already running for the athlete (it then runs once more)."""
    if not _claim_hr_rescore(athlete_id):
        return False
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        def _thread_job() -> None:
            _run_hr_rescore(db, athlete_id)
            from app.services.athlete_profile import _invalidate_profile_caches_sync

            _invalidate_profile_caches_sync(athlete_id)

        threading.Thread(target=_thread_job, name=f"hr-rescore-{athlete_id}", daemon=True).start()
        return True

    from app.core.cache_invalidation import invalidate_athlete_caches
    from app.services.background import spawn

    async def _job() -> None:
        await asyncio.to_thread(_run_hr_rescore, db, athlete_id)
        await invalidate_athlete_caches(athlete_id, workouts=True, profile=True)

    spawn(_job(), job="hr_anchor_rescore")
    return True
