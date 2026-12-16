from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone, date as date_type
from typing import Any, Optional

from fastapi import HTTPException, status

from app.core.cache_invalidation import invalidate_athlete_caches
from app.core.log_config import log_context
from app.services import whoop
from app.models.biometrics import DailyBiometrics
from app.models.workout import WorkoutPayload
from app.services.ai_coach import invalidate_context_cache
from app.services.processing import fetch_rows_newest_first, process_and_save_biometrics, process_and_save_workout, recalculate_tss_history
from app.dependencies import get_admin_db
from app.services.token_crypto import decrypt_oauth_row
from app.services.token_refresh import claim_and_refresh_whoop_token

logger = logging.getLogger(__name__)

_WHOOP_SPORT_NAMES: dict[str, tuple[str, ...]] = {
    "strength": (
        "weightlifting", "weightlifting_msk", "powerlifting", "weight lifting", "strength training",
        "strength_training", "gym", "strength", "functional fitness", "functional_fitness", "crossfit",
    ),
    "run": ("running", "run", "treadmill run", "treadmill", "track & field", "trail running"),
    "bike": (
        "cycling", "bike", "biking", "indoor cycling", "spin", "spinning", "stationary bike",
        "peloton", "mountain biking", "assault bike",
    ),
    "swim": ("swimming", "swim"),
    "row": ("rowing", "row", "rower", "erg", "ergometer"),
    "mobility": (
        "yoga", "mobility", "stretching", "stretch", "pilates", "barre", "tai chi", "tai_chi",
        "meditation",
    ),
}
_WHOOP_SPORT_BY_NAME = {name: sport for sport, names in _WHOOP_SPORT_NAMES.items() for name in names}
# WHOOP sport ids (when only the id is sent).
_WHOOP_SPORT_BY_ID = {1: "run", 8: "bike", 66: "strength", 70: "swim", 44: "mobility"}


def map_whoop_sport(sport: object) -> str:
    """A WHOOP sport name or id -> workouts.sport. Used by both the webhook
    (routers/sync.py) and the backfill, so the two can't label one workout differently."""
    if isinstance(sport, str):
        s = sport.strip().lower()
        if s.isdigit():
            return _WHOOP_SPORT_BY_ID.get(int(s), "other")
        return _WHOOP_SPORT_BY_NAME.get(s, "other")
    if isinstance(sport, int) and not isinstance(sport, bool):
        return _WHOOP_SPORT_BY_ID.get(sport, "other")
    return "other"


def _parse_dt(value: str) -> datetime:
    # WHOOP uses RFC3339 with Z.
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _pct(part_ms: Optional[float], total_ms: Optional[float]) -> Optional[float]:
    if not part_ms or not total_ms:
        return None
    if total_ms <= 0:
        return None
    return round((part_ms / total_ms) * 100.0, 1)


def _load_whoop_tokens(db: Any, athlete_id: str) -> tuple[str | None, str | None]:
    res = (
        db.table("oauth_tokens")
        .select("access_token, refresh_token")
        .eq("athlete_id", athlete_id)
        .eq("provider", "whoop")
        .maybe_single()
        .execute()
    )
    row = decrypt_oauth_row(res.data if res else None)
    if not row:
        return None, None
    return row.get("access_token"), row.get("refresh_token")


async def _ensure_valid_whoop_access_token(
    athlete_id: str,
    access_token: str,
    refresh_token: str | None,
    db: Any,
) -> str:
    """
    Return a working WHOOP access token. Refresh and persist when the stored token expired.
    """
    try:
        await whoop.fetch_profile(access_token)
        return access_token
    except HTTPException as e:  # expected: 401 falls through to the refresh path below
        if e.status_code != status.HTTP_401_UNAUTHORIZED:
            raise

    if not refresh_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="WHOOP access token expired; reconnect WHOOP in profile settings",
        )

    # Shares the same DB-level claim as token_refresh.py's proactive sweep,
    # so a concurrent replica hitting this same reactive path (e.g. both
    # replicas' startup backfills at once) never calls WHOOP's refresh
    # endpoint for the same refresh_token concurrently — see
    # token_refresh.claim_and_refresh_whoop_token for why that matters.
    token_data = await claim_and_refresh_whoop_token(db, athlete_id, refresh_token)
    if token_data is None:
        # Another replica is refreshing this token right now — poll briefly
        # for it to land rather than racing our own refresh call.
        for _ in range(5):
            await asyncio.sleep(1.0)
            access_token, refresh_token = await asyncio.to_thread(_load_whoop_tokens, db, athlete_id)
            if access_token:
                try:
                    await whoop.fetch_profile(access_token)
                    return access_token
                except HTTPException as e:  # expected: 401 = other replica's token not landed yet; keep polling
                    if e.status_code != status.HTTP_401_UNAUTHORIZED:
                        raise
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="WHOOP access token expired; reconnect WHOOP in profile settings",
        )

    new_access = token_data.get("access_token")
    if not new_access:
        raise HTTPException(
            status_code=502,
            detail="WHOOP token refresh returned no access_token",
        )
    logger.info("[whoop.backfill] refreshed access token")
    return new_access


async def backfill_historical_data(
    athlete_id: str,
    access_token: str,
    db: Any = None,
    days: int = 90,
    *,
    hours: int | None = None,
    include_workouts: bool = True,
) -> None:
    """
    Pull historical WHOOP sleep/recovery/workouts and persist into Supabase.
    This is intended to run right after OAuth connect.

    When ``hours`` is set it takes precedence over ``days`` (startup self-heal window).
    """
    with log_context(athlete_id=athlete_id):
        try:
            await _backfill_historical_data_impl(
                athlete_id,
                access_token,
                db,
                days,
                hours=hours,
                include_workouts=include_workouts,
            )
        except Exception:
            logger.exception("[whoop.backfill] FAILED")


async def backfill_biometrics_only(
    athlete_id: str, access_token: str, db: Any = None, days: int = 90
) -> None:
    """Fast path: sleep + recovery only (fills empty biometrics table)."""
    await backfill_historical_data(
        athlete_id, access_token, db, days, include_workouts=False
    )


async def _backfill_historical_data_impl(
    athlete_id: str,
    access_token: str,
    db: Any = None,
    days: int = 90,
    *,
    hours: int | None = None,
    include_workouts: bool = True,
) -> None:
    # If no DB provided (common for background tasks), create one.
    if db is None:
        db = get_admin_db()

    stored_access, refresh_token = await asyncio.to_thread(_load_whoop_tokens, db, athlete_id)
    if stored_access:
        access_token = stored_access

    access_token = await _ensure_valid_whoop_access_token(
        athlete_id, access_token, refresh_token, db
    )

    # 0) Fetch Profile & Update Athlete (moved from sync.py for speed)
    logger.info("[whoop.backfill] Fetching profile")
    try:
        profile = await whoop.fetch_profile(access_token)
        measurements = await whoop.fetch_body_measurement(access_token)

        # Parse weight — WHOOP v2 returns weight_kilograms
        raw_weight = measurements.get("weight_kilograms") or measurements.get("weight_kg")
        weight_kg = round(float(raw_weight), 2) if raw_weight else None

        # Parse height — WHOOP v2 returns height_meters; convert to cm
        raw_height_cm = measurements.get("height_cm")
        raw_height_m = (measurements.get("height_meters")
                        or measurements.get("height_meter")
                        or measurements.get("height_m"))
        height_cm = (round(float(raw_height_cm), 1) if raw_height_cm
                     else round(float(raw_height_m) * 100.0, 1) if raw_height_m
                     else None)

        # Only fill profile fields the athlete hasn't set: this runs on every connect
        # and startup backfill, and used to overwrite a chosen name, a measured max HR
        # (which drives HR zones) and height with WHOOP's values.
        current = (
            await asyncio.to_thread(db.table("athletes").select("display_name, height_cm, max_hr").eq("id", athlete_id).limit(1).execute)
        )
        current_row = ((current.data if current else None) or [{}])[0] or {}
        profile_update = {}
        if profile.get("first_name") and not current_row.get("display_name"):
            profile_update["display_name"] = profile["first_name"]
        if height_cm is not None and not current_row.get("height_cm"):
            profile_update["height_cm"] = height_cm
        if measurements.get("max_heart_rate") and not current_row.get("max_hr"):
            profile_update["max_hr"] = measurements["max_heart_rate"]

        # Also update the oauth_token with the external_user_id
        if profile.get("user_id"):
            await asyncio.to_thread(
                db.table("oauth_tokens").update({
                    "external_user_id": str(profile.get("user_id"))
                }).eq("athlete_id", athlete_id).eq("provider", "whoop").execute
            )

        if profile_update:
            await asyncio.to_thread(db.table("athletes").update(profile_update).eq("id", athlete_id).execute)
            await invalidate_athlete_caches(athlete_id, profile=True)

        # Weight/height into the athlete's *local* today, respecting source priority
        # (a manual entry outranks WHOOP).
        from app.services.processing import write_body_metrics
        from app.services.time_utils import athlete_local_date

        today = await asyncio.to_thread(athlete_local_date, db, athlete_id)
        fields = write_body_metrics(db, athlete_id, today, "whoop", weight_kg=weight_kg, height_cm=height_cm)
        if fields:
            logger.info("[whoop.backfill] wrote body metrics date=%s fields=%s", today.isoformat(), fields)
    except Exception:
        logger.warning("[whoop.backfill] Failed to update profile/measurements", exc_info=True)

    end = datetime.now(timezone.utc)
    if hours is not None:
        start = end - timedelta(hours=hours)
    else:
        start = end - timedelta(days=days)
    start_s = start.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    end_s = end.isoformat(timespec="milliseconds").replace("+00:00", "Z")

    logger.info("[whoop.backfill] start=%s end=%s", start_s, end_s)

    # Fetch athlete timezone for correct date mapping
    try:
        athlete_res = (
            await asyncio.to_thread(
                db.table("athletes")
                .select("timezone_offset_min")
                .eq("id", athlete_id)
                .maybe_single()
                .execute
            )
        )
        offset = (athlete_res.data.get("timezone_offset_min") or 0) if (athlete_res and athlete_res.data) else 0
    except Exception:
        logger.warning("[whoop.backfill] couldn't read timezone offset; using UTC", exc_info=True)
        offset = 0

    # Biometrics first (sleep + recovery) so the dashboard has HRV/sleep even if the
    # workout loop is slow or the Cloud Run instance times out later.
    sleeps = await whoop.fetch_collection(access_token, "activity/sleep", start_s, end_s)
    logger.info("[whoop.backfill] sleeps=%d", len(sleeps))

    cycle_wake_dates: dict[Any, date_type] = {}
    sleeps_saved = 0
    sleeps_skipped = 0
    sleeps_failed = 0
    first_sleep_err: BaseException | None = None

    for slp in sleeps:
        start_time = slp.get("start")
        if not start_time:
            sleeps_skipped += 1
            continue

        score_state = slp.get("score_state")
        if score_state and score_state != "SCORED":
            sleeps_skipped += 1
            continue

        score = (slp.get("score") or {}) if isinstance(slp.get("score"), dict) else {}
        stage = (score.get("stage_summary") or {}) if isinstance(score.get("stage_summary"), dict) else {}

        light = stage.get("total_light_sleep_time_milli")
        deep = stage.get("total_slow_wave_sleep_time_milli")
        rem = stage.get("total_rem_sleep_time_milli")
        awake = stage.get("total_awake_time_milli")

        total_sleep_ms = sum(v for v in (light, deep, rem) if isinstance(v, (int, float)))
        if not total_sleep_ms or total_sleep_ms <= 0:
            sleeps_skipped += 1
            continue

        wake_dt = _parse_dt(slp.get("end") or start_time)
        local_wake = wake_dt + timedelta(minutes=offset)
        d = local_wake.date()
        cycle_id = slp.get("cycle_id")
        if cycle_id is not None and not slp.get("nap"):
            cycle_wake_dates[cycle_id] = d
        external_id = str(slp.get("id"))

        payload = DailyBiometrics(
            date=d,
            source="whoop",
            external_id=external_id,
            hrv_rmssd=None,
            resting_hr=None,
            sleep_duration_min=int(total_sleep_ms / 60000),
            sleep_score=score.get("sleep_performance_percentage"),
            sleep_deep_pct=_pct(deep, total_sleep_ms),
            sleep_rem_pct=_pct(rem, total_sleep_ms),
            sleep_light_pct=_pct(light, total_sleep_ms),
            sleep_awake_pct=round((awake / (total_sleep_ms + awake)) * 100, 1) if (total_sleep_ms and awake) else 0.0,
            sleep_bedtime=datetime.fromisoformat(start_time.replace("Z", "+00:00")),
            sleep_wakeup=datetime.fromisoformat((slp.get("end") or start_time).replace("Z", "+00:00")),
            is_nap=slp.get("nap", False),
            sleep_need_min=None,
            sleep_debt_min=None,
            skin_temp=None,
            spo2_pct=None,
        )
        try:
            await asyncio.to_thread(
                process_and_save_biometrics, payload, athlete_id, db, skip_pmc_recalc=True
            )
            sleeps_saved += 1
        except Exception as e:
            sleeps_failed += 1
            first_sleep_err = first_sleep_err or e
            logger.debug(
                "[whoop.backfill] sleep_upsert_failed date=%s external_id=%s", d, external_id, exc_info=True
            )
    if sleeps_failed:
        logger.warning(
            "[whoop.backfill] sleep_upsert_failed count=%d of %d (first error attached)",
            sleeps_failed, len(sleeps), exc_info=first_sleep_err,
        )

    recoveries = await whoop.fetch_collection(access_token, "recovery", start_s, end_s)
    logger.info("[whoop.backfill] recoveries=%d", len(recoveries))

    recoveries_saved = 0
    recoveries_skipped = 0
    recoveries_failed = 0
    first_recovery_err: BaseException | None = None

    for rec in recoveries:
        score = (rec.get("score") or {}) if isinstance(rec.get("score"), dict) else {}
        if not whoop.recovery_is_scored(rec):
            recoveries_skipped += 1
            continue

        cycle_id = rec.get("cycle_id")
        d = cycle_wake_dates.get(cycle_id)
        if d is None:
            created_at = rec.get("created_at")
            if not created_at:
                recoveries_skipped += 1
                continue
            utc_created = _parse_dt(created_at)
            d = (utc_created + timedelta(minutes=offset)).date()

        payload = DailyBiometrics(
            date=d,
            source="whoop",
            hrv_rmssd=score.get("hrv_rmssd_milli") or score.get("hrv_rmssd_ms"),
            resting_hr=score.get("resting_heart_rate"),
            sleep_duration_min=None,
            sleep_score=None,
            sleep_deep_pct=None,
            sleep_rem_pct=None,
            sleep_need_min=None,
            sleep_debt_min=None,
            skin_temp=score.get("skin_temp_celsius"),
            spo2_pct=score.get("spo2_percentage"),
            recovery_score=score.get("recovery_score"),
        )
        try:
            await asyncio.to_thread(
                process_and_save_biometrics, payload, athlete_id, db, skip_pmc_recalc=True
            )
            recoveries_saved += 1
        except Exception as e:
            recoveries_failed += 1
            first_recovery_err = first_recovery_err or e
            logger.debug("[whoop.backfill] recovery_upsert_failed date=%s", d, exc_info=True)
    if recoveries_failed:
        logger.warning(
            "[whoop.backfill] recovery_upsert_failed count=%d of %d (first error attached)",
            recoveries_failed, len(recoveries), exc_info=first_recovery_err,
        )

    bio_count_res = (
        await asyncio.to_thread(
            db.table("biometrics")
            .select("id", count="exact")
            .eq("athlete_id", athlete_id)
            .execute
        )
    )
    bio_rows = bio_count_res.count if bio_count_res else 0
    logger.info(
        "[whoop.backfill] biometrics sleeps_saved=%d sleeps_skipped=%d "
        "recoveries_saved=%d recoveries_skipped=%d biometrics_rows=%s",
        sleeps_saved, sleeps_skipped, recoveries_saved, recoveries_skipped, bio_rows,
    )

    if include_workouts:
        workouts = await whoop.fetch_collection(access_token, "activity/workout", start_s, end_s)
        logger.info("[whoop.backfill] workouts=%d", len(workouts))
    else:
        workouts = []
        logger.info("[whoop.backfill] skipping workout ingest (biometrics-only mode)")

    workouts_failed = 0
    first_workout_err: BaseException | None = None
    for idx, w in enumerate(workouts, start=1):
        w_start = w.get("start")
        w_end = w.get("end")
        if not w_start or not w_end:
            continue

        start_dt = _parse_dt(w_start)
        end_dt = _parse_dt(w_end)
        duration_seconds = int(max(0, (end_dt - start_dt).total_seconds()))

        score = (w.get("score") or {}) if isinstance(w.get("score"), dict) else {}
        zone = score.get("zone_durations") if isinstance(score.get("zone_durations"), dict) else {}
        z1_pct, z2_pct, z3_pct, z4_pct, z5_pct = whoop.hr_zone_pct_from_whoop_zone_millis(zone)

        external_id = str(w.get("v1_id") or w.get("id"))
        display_name = (w.get("sport_name") or "Workout")
        # The same mapping as the WHOOP webhook (routers/sync.py), so a re-sync can't relabel.
        sport_name = map_whoop_sport(w.get("sport_name") or w.get("sport_id"))

        payload = WorkoutPayload(
            source="whoop",
            external_id=external_id,
            sport=sport_name,
            title=display_name,
            started_at=start_dt,
            ended_at=end_dt,
            duration_seconds=duration_seconds,
            distance_m=score.get("distance_meter"),
            avg_hr=score.get("average_heart_rate"),
            max_hr=score.get("max_heart_rate"),
            hr_zone_0_pct=None,
            hr_zone_1_pct=z1_pct,
            hr_zone_2_pct=z2_pct,
            hr_zone_3_pct=z3_pct,
            hr_zone_4_pct=z4_pct,
            hr_zone_5_pct=z5_pct,
        )
        try:
            await process_and_save_workout(payload, athlete_id, db, skip_tss_recalc=True)
        except Exception as e:
            # Don't let a single bad record kill the whole backfill.
            workouts_failed += 1
            first_workout_err = first_workout_err or e
            logger.debug(
                "[whoop.backfill] workout_upsert_failed external_id=%s sport=%s",
                external_id, sport_name, exc_info=True,
            )
            continue
        if idx % 25 == 0 or idx == len(workouts):
            logger.info("[whoop.backfill] workouts progress %d/%d", idx, len(workouts))
    if workouts_failed:
        logger.warning(
            "[whoop.backfill] workout_upsert_failed count=%d of %d (first error attached)",
            workouts_failed, len(workouts), exc_info=first_workout_err,
        )

    await asyncio.to_thread(recalculate_tss_history, athlete_id, db)

    # Refresh readiness scores now that PMC exists (skipped per-row during batch ingest).
    if bio_rows and bio_rows > 0:
        bio_dates = await asyncio.to_thread(
            fetch_rows_newest_first,
            lambda: db.table("biometrics")
            .select("date,hrv_rmssd,resting_hr,recovery_score,sleep_score")
            .eq("athlete_id", athlete_id)
            .gte("date", start.date().isoformat()),
            "date",
        )
        readiness_failed = 0
        first_readiness_err: BaseException | None = None
        for row in bio_dates:
            try:
                d_raw = row.get("date")
                if not d_raw:
                    continue
                refresh = DailyBiometrics(
                    date=date_type.fromisoformat(str(d_raw)[:10]),
                    source="whoop",
                    hrv_rmssd=float(row["hrv_rmssd"]) if row.get("hrv_rmssd") is not None else None,
                    resting_hr=row.get("resting_hr"),
                    recovery_score=row.get("recovery_score"),
                    sleep_score=row.get("sleep_score"),
                )
                await asyncio.to_thread(
                    process_and_save_biometrics, refresh, athlete_id, db, skip_pmc_recalc=True
                )
            except Exception as e:
                readiness_failed += 1
                first_readiness_err = first_readiness_err or e
                logger.debug("[whoop.backfill] readiness_refresh_failed date=%s", row.get("date"), exc_info=True)
        if readiness_failed:
            logger.warning(
                "[whoop.backfill] readiness_refresh_failed count=%d of %d (first error attached)",
                readiness_failed, len(bio_dates), exc_info=first_readiness_err,
            )

    invalidate_context_cache(athlete_id)
    logger.info("[whoop.backfill] complete")


async def backfill_recent(hours: int = 24) -> None:
    """Self-heal missed WHOOP webhooks after deploy/restart for all connected athletes."""
    db = get_admin_db()
    try:
        res = (
            await asyncio.to_thread(
                db.table("oauth_tokens")
                .select("athlete_id, access_token")
                .eq("provider", "whoop")
                .execute
            )
        )
        rows = [decrypt_oauth_row(r) for r in (res.data or [])]
    except Exception:
        logger.exception("[whoop.startup_backfill] failed to list WHOOP tokens")
        return

    logger.info("[whoop.startup_backfill] starting hours=%d athletes=%d", hours, len(rows))
    processed = 0
    for row in rows:
        athlete_id = row.get("athlete_id")
        access_token = row.get("access_token")
        if not athlete_id:
            continue
        with log_context(athlete_id=athlete_id):
            if not access_token:
                logger.info("[whoop.startup_backfill] skip (no access_token)")
                continue
            try:
                await backfill_historical_data(
                    athlete_id, access_token, db, hours=hours, include_workouts=True
                )
                processed += 1
            except Exception:
                logger.exception("[whoop.startup_backfill] failed")

    logger.info(
        "[whoop.startup_backfill] complete hours=%d athletes=%d processed=%d",
        hours, len(rows), processed,
    )
