"""Apple Health (HealthKit) read-only sync from the iOS app.

HealthKit has no server API: the iOS app reads the samples the user allowed (sleep, resting
heart rate, HRV, workouts, weight) on the device and posts them here. Astraphe AI never writes
to HealthKit (App Store Review Guideline 2.5.1 / 5.1.3: Health data is used only to provide
the coaching service, never for advertising or data mining, never sold, and is not stored in
iCloud). The data goes through the same save paths and merge priority as every other
provider, under source ``healthkit`` (already allowed by every source CHECK and ranked in
``processing.SOURCE_PRIORITY``: below Garmin / WHOOP / Intervals.icu sensors).

Connection state: an ``oauth_tokens`` row with provider ``healthkit`` holds no credential
(HealthKit grants live on the device). It records when the user accepted the in-app Apple
Health explainer (``consented_at`` / ``consent_version``), makes ``/v1/sync/status`` show
Apple Health as connected, and goes away on unlink (``DELETE /v1/sync/healthkit``), on
health-data consent withdrawal and with the account. A sync without it is refused, so a
phone that was unlinked elsewhere stops sending data.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, ValidationError

from app.core.cache_invalidation import invalidate_athlete_caches
from app.dependencies import (
    action_rate_limit,
    get_admin_db,
    get_current_athlete,
    get_user_db,
    require_health_data_consent,
)
from app.models.biometrics import DailyBiometrics
from app.models.workout import MAX_DURATION_SECONDS, WorkoutPayload
from app.services.token_crypto import encrypt_oauth_fields

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/healthkit", tags=["Apple Health"])

PROVIDER = "healthkit"
# Bump when the in-app Apple Health explainer (mobile healthKitConsent.ts) changes.
HEALTHKIT_CONSENT_VERSION = "2026-12-31"
# No credential exists; access_token is NOT NULL, so the row holds a fixed marker.
_MARKER_TOKEN = "healthkit-on-device"

MAX_DAYS_BACK = 30  # the app reads at most the last 30 days
# What one sync saves (newest first). The request may carry more (a buggy or long-offline
# client): the rest is ignored rather than failing the whole sync, which would leave the
# app retrying the same window. The hard caps below only bound the request size.
MAX_DAYS = 31
MAX_WORKOUTS = 200
MAX_WEIGH_INS = 200
_REQUEST_CAP = 1000

# HKWorkoutActivityType names (as the Capacitor plugin reports them) -> workouts.sport.
_HK_SPORT = {
    "running": "run",
    "wheelchairrunpace": "run",
    "cycling": "bike",
    "swimming": "swim",
    "rowing": "row",
    "functionalstrengthtraining": "strength",
    "traditionalstrengthtraining": "strength",
    "coretraining": "strength",
    "highintensityintervaltraining": "strength",
    "crosstraining": "strength",
    "yoga": "mobility",
    "pilates": "mobility",
    "flexibility": "mobility",
    "mindandbody": "mobility",
    "taichi": "mobility",
    "cooldown": "mobility",
}


def hk_sport(activity_type: str | None) -> str:
    """workouts.sport for a HealthKit activity type; anything else is ``other``."""
    return _HK_SPORT.get((activity_type or "").strip().lower(), "other")


# ---------------------------------------------------------------------------
# Payloads (the app converts the plugin's units: minutes, kg, metres, bpm, ms)
# ---------------------------------------------------------------------------


class HealthKitConnectPayload(BaseModel):
    # True only after the user accepted the in-app Apple Health explainer, which the app
    # shows before iOS's own permission prompt.
    consent: bool = False


class HealthKitSleep(BaseModel):
    start: datetime
    end: datetime
    asleep_min: float = Field(ge=0, le=1440)
    deep_min: Optional[float] = Field(None, ge=0, le=1440)
    rem_min: Optional[float] = Field(None, ge=0, le=1440)
    core_min: Optional[float] = Field(None, ge=0, le=1440)


class HealthKitDay(BaseModel):
    date: date
    resting_hr: Optional[float] = None
    # Apple reports HRV as SDNN (ms). It is stored in the HRV field the recovery baseline
    # uses; the baseline compares a person against their own recent values.
    hrv_ms: Optional[float] = None
    sleep: Optional[HealthKitSleep] = None


class HealthKitWorkout(BaseModel):
    uuid: str = Field(min_length=1, max_length=64)
    activity_type: str = Field("Other", max_length=64)
    start: datetime
    end: Optional[datetime] = None
    duration_s: int = Field(ge=0, le=MAX_DURATION_SECONDS)
    distance_m: Optional[float] = Field(None, ge=0, le=2_000_000)
    calories: Optional[float] = Field(None, ge=0, le=50_000)
    avg_hr: Optional[int] = Field(None, ge=20, le=250)
    max_hr: Optional[int] = Field(None, ge=20, le=250)


class HealthKitWeighIn(BaseModel):
    date: date  # the local day the app attributes it to
    measured_at: datetime
    weight_kg: float


class HealthKitSyncPayload(BaseModel):
    # Items are parsed one by one (parse_items): one bad reading is dropped, not a 422.
    days: list[dict[str, Any]] = Field(default_factory=list, max_length=_REQUEST_CAP)
    workouts: list[dict[str, Any]] = Field(default_factory=list, max_length=_REQUEST_CAP)
    weigh_ins: list[dict[str, Any]] = Field(default_factory=list, max_length=_REQUEST_CAP)


def _lenient(model: type[BaseModel], item: Any) -> Optional[BaseModel]:
    """Validate one item. Invalid optional fields (an implausible heart rate, a bad sleep
    block) are dropped and the rest kept; an item whose required fields are invalid is None."""
    if not isinstance(item, dict):
        return None
    try:
        return model.model_validate(item)
    except ValidationError as e:
        bad = {err["loc"][0] for err in e.errors() if err.get("loc")}
        fields = model.model_fields
        if not bad or any(b not in fields or fields[b].is_required() for b in bad):
            return None
        try:
            return model.model_validate({k: v for k, v in item.items() if k not in bad})
        except ValidationError:
            return None


def parse_items(model: type[BaseModel], items: list[Any]) -> list[Any]:
    return [m for m in (_lenient(model, i) for i in items) if m is not None]


# ---------------------------------------------------------------------------
# Mapping
# ---------------------------------------------------------------------------


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _in_window(day: date, today: date) -> bool:
    # A day of slack each way: "today" is UTC, the app's days are local.
    return today - timedelta(days=MAX_DAYS_BACK + 1) <= day <= today + timedelta(days=1)


def _pct(part: Optional[float], whole: float) -> Optional[float]:
    if part is None or whole <= 0:
        return None
    return round(min(100.0, max(0.0, part / whole * 100.0)), 1)


def day_to_biometrics(day: HealthKitDay) -> Optional[DailyBiometrics]:
    """One HealthKit day -> DailyBiometrics (source healthkit), or None when it has nothing."""
    fields: dict[str, Any] = {}
    if day.resting_hr is not None:
        fields["resting_hr"] = int(round(day.resting_hr))
    if day.hrv_ms is not None:
        fields["hrv_rmssd"] = round(float(day.hrv_ms), 1)
    s = day.sleep
    if s is not None:
        start, end = _aware(s.start), _aware(s.end)
        in_bed = (end - start).total_seconds() / 60.0
        if 0 < in_bed <= 24 * 60 and s.asleep_min > 0:
            asleep = min(float(s.asleep_min), in_bed)
            fields.update(
                sleep_bedtime=start,
                sleep_wakeup=end,
                sleep_duration_min=int(round(asleep)),
                # Processing derives asleep = in bed x (1 - awake%) for a session.
                sleep_awake_pct=round(max(0.0, (1.0 - asleep / in_bed) * 100.0), 1),
            )
            if any(v for v in (s.deep_min, s.rem_min, s.core_min)):
                # Stage shares of time asleep (deep + REM + light = 100), like Garmin / WHOOP.
                fields.update(
                    sleep_deep_pct=_pct(s.deep_min or 0.0, asleep),
                    sleep_rem_pct=_pct(s.rem_min or 0.0, asleep),
                    sleep_light_pct=_pct(s.core_min or 0.0, asleep),
                )
    if not fields:
        return None
    bio = DailyBiometrics(date=day.date, source=PROVIDER, **fields)
    if bio.sleep_bedtime is not None:
        # One HealthKit night per date: a re-sync replaces it instead of adding another.
        bio.external_id = f"{PROVIDER}_{day.date.isoformat()}"
    return bio


def workout_to_payload(w: HealthKitWorkout) -> WorkoutPayload:
    start = _aware(w.start)
    end = _aware(w.end) if w.end is not None else start + timedelta(seconds=w.duration_s)
    return WorkoutPayload(
        source=PROVIDER,
        external_id=w.uuid,
        sport=hk_sport(w.activity_type),
        started_at=start,
        ended_at=end,
        duration_seconds=w.duration_s,
        distance_m=w.distance_m if w.distance_m else None,
        calories=w.calories,
        avg_hr=w.avg_hr,
        max_hr=w.max_hr,
    )


# ---------------------------------------------------------------------------
# Connection marker
# ---------------------------------------------------------------------------


def _is_connected_sync(admin_db: Any, athlete_id: str) -> bool:
    res = (
        admin_db.table("oauth_tokens")
        .select("id")
        .eq("athlete_id", athlete_id)
        .eq("provider", PROVIDER)
        .execute()
    )
    return bool(getattr(res, "data", None))


@router.post(
    "/connect",
    dependencies=[
        Depends(require_health_data_consent),
        Depends(action_rate_limit("healthkit_connect", 10, 3600, "Too many attempts. Try again later.")),
    ],
)
async def connect_healthkit(
    payload: HealthKitConnectPayload,
    athlete_id: str = Depends(get_current_athlete),
    admin_db=Depends(get_admin_db),
):
    """Record that the user accepted the Apple Health explainer and linked Apple Health."""
    if not payload.consent:
        raise HTTPException(status_code=400, detail="Review and accept how Astraphe AI uses Apple Health data first.")
    row = encrypt_oauth_fields(
        {
            "athlete_id": athlete_id,
            "provider": PROVIDER,
            "access_token": _MARKER_TOKEN,
            "refresh_token": None,
            "external_user_id": None,
            "consented_at": datetime.now(timezone.utc).isoformat(),
            "consent_version": HEALTHKIT_CONSENT_VERSION,
        }
    )
    await asyncio.to_thread(
        admin_db.table("oauth_tokens").upsert(row, on_conflict="athlete_id,provider").execute
    )
    return {"status": "success", "provider": PROVIDER, "connected": True, "consent_version": HEALTHKIT_CONSENT_VERSION}


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------


def _save_weigh_ins_sync(db: Any, athlete_id: str, rows: list[HealthKitWeighIn], today: date) -> int:
    from app.services.weight import TABLE, refresh_daily_weight, valid_weight

    out: list[dict[str, Any]] = []
    for w in rows:
        kg = valid_weight(w.weight_kg)
        if kg is None or not _in_window(w.date, today):
            continue
        measured = _aware(w.measured_at).astimezone(timezone.utc)
        out.append({
            "athlete_id": athlete_id,
            "date": w.date.isoformat(),
            "measured_at": measured.isoformat(),
            "weight_kg": kg,
            "source": PROVIDER,
            # HealthKit sample timestamps are stable; a re-sync updates the same reading.
            # deleted_at isn't sent, so a re-sync never restores one the athlete deleted.
            "external_id": f"hk:{measured.isoformat()}",
            "time_known": True,
        })
    if not out:
        return 0
    db.table(TABLE).upsert(out, on_conflict="athlete_id,source,external_id").execute()
    for d in sorted({r["date"] for r in out}):
        refresh_daily_weight(db, athlete_id, date.fromisoformat(d))
    return len(out)


def _save_days_sync(db: Any, athlete_id: str, days: list[DailyBiometrics]) -> int:
    from app.services.processing import process_and_save_biometrics

    # Oldest first in one thread: each day reads the one before. Only the newest
    # propagates forward (the earlier ones are rewritten by the loop anyway).
    days = sorted(days, key=lambda d: d.date)
    for i, bio in enumerate(days):
        process_and_save_biometrics(bio, athlete_id, db, propagate_forward=(i == len(days) - 1))
    return len(days)


@router.post(
    "/sync",
    dependencies=[
        Depends(require_health_data_consent),
        Depends(action_rate_limit("healthkit_sync", 30, 3600, "Apple Health synced recently. Try again later.")),
    ],
)
async def sync_healthkit(
    payload: HealthKitSyncPayload,
    athlete_id: str = Depends(get_current_athlete),
    db=Depends(get_user_db),
    admin_db=Depends(get_admin_db),
):
    """Save what the iOS app read from Apple Health (read-only; nothing is written back)."""
    if not await asyncio.to_thread(_is_connected_sync, admin_db, athlete_id):
        raise HTTPException(status_code=409, detail="Apple Health isn't connected. Connect it in Connected apps.")

    from app.core.executors import run_long_blocking
    from app.services.ai_coach import invalidate_context_cache
    from app.services.processing import process_and_save_workout, recalculate_tss_history

    today = datetime.now(timezone.utc).date()
    # One entry per date (the last one sent wins), newest MAX_DAYS kept.
    by_date = {d.date: d for d in parse_items(HealthKitDay, payload.days) if _in_window(d.date, today)}
    days = sorted(by_date.values(), key=lambda d: d.date)[-MAX_DAYS:]
    bios = [b for b in (day_to_biometrics(d) for d in days) if b is not None]
    workouts = sorted(
        (
            w for w in parse_items(HealthKitWorkout, payload.workouts)
            if w.duration_s > 0 and _in_window(_aware(w.start).date(), today)
        ),
        key=lambda w: _aware(w.start),
    )[-MAX_WORKOUTS:]
    weigh_ins = sorted(
        parse_items(HealthKitWeighIn, payload.weigh_ins), key=lambda w: _aware(w.measured_at)
    )[-MAX_WEIGH_INS:]

    saved_workouts = 0
    earliest: Optional[datetime] = None
    try:
        for w in workouts:
            wp = workout_to_payload(w)
            await process_and_save_workout(wp, athlete_id, db, skip_tss_recalc=True)
            saved_workouts += 1
            start = _aware(w.start)
            earliest = start if earliest is None or start < earliest else earliest
        if earliest is not None:
            from app.services.processing import PMC_INGEST_MARGIN, pmc_since_for_instants

            since = pmc_since_for_instants(earliest, margin=PMC_INGEST_MARGIN)
            await asyncio.to_thread(recalculate_tss_history, athlete_id, db, since=since)
        saved_weigh_ins = await asyncio.to_thread(_save_weigh_ins_sync, db, athlete_id, weigh_ins, today)
        saved_days = await run_long_blocking(_save_days_sync, db, athlete_id, bios) if bios else 0
    except Exception:  # noqa: BLE001
        logger.exception("[healthkit] sync failed")
        raise HTTPException(status_code=500, detail="Couldn't save your Apple Health data. Please try again.")

    invalidate_context_cache(athlete_id)
    await invalidate_athlete_caches(athlete_id, workouts=bool(saved_workouts))
    return {
        "status": "success",
        "provider": PROVIDER,
        "days": saved_days,
        "workouts": saved_workouts,
        "weigh_ins": saved_weigh_ins,
    }
