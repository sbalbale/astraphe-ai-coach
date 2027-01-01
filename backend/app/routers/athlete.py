from fastapi import APIRouter, HTTPException, Depends, Query, Request
from datetime import date, datetime, timedelta
from typing import Optional, List
import asyncio
import json
import logging

import numpy as np
from pydantic import ValidationError

from app.models.athlete import AthleteState, AthleteProfileUpdate
from app.models.consent import age_band
from app.services.algorithms import compute_z_score
from app.services import identifier_scrub
from app.services.hr_zones import athlete_dict_with_hr_zones, get_athlete_zones, optional_canonical_hr_zone_method
from app.services.resend_service import sync_marketing_contact
from app.services.anchor_history import (
    ANCHOR_FIELDS,
    HR_ANCHOR_FIELDS,
    hr_anchors_changed,
    record_change as record_anchor_change,
    rescore_and_rebuild,
    schedule_hr_rescore,
)
from app.services.background import spawn as spawn_background
from app.services.athlete_profile import (
    ProfileValueError,
    fetch_latest_weight_kg_sync,
    normalize_profile_update,
    record_manual_weight_sync,
)
from app.services.processing import fetch_rows_newest_first
from app.services.planned_tss_rates import gym_rates
from app.dependencies import (
    get_current_athlete,
    get_current_user_email,
    get_recently_authenticated_user,
    get_user_db,
    get_admin_db,
    run_supabase_call,
)
from app.core.cache_invalidation import invalidate_athlete_caches
from app.core.redis import get_redis
from app.services.time_utils import athlete_local_date, invalidate_timezone_offset

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/athlete", tags=["Athlete"])

def _calc_biometrics_streak_days(bio_rows: list) -> int:
    """
    Calculates consecutive days of biometrics availability ending at the most recent date.
    Assumes `bio_rows` are ordered by date desc and contain a `date` field (ISO string).
    """
    if not bio_rows:
        return 0

    dates: list[date] = []
    for r in bio_rows:
        d = r.get("date")
        if not d:
            continue
        try:
            # Supabase can return YYYY-MM-DD or full ISO datetime strings
            dates.append(date.fromisoformat(str(d)[:10]))
        except Exception:  # expected: skip rows with an unparseable date
            continue

    if not dates:
        return 0

    # Ensure unique + sorted desc (db order should already be desc, but be defensive)
    uniq = sorted(set(dates), reverse=True)
    streak = 1
    for i in range(1, len(uniq)):
        if (uniq[i - 1] - uniq[i]).days == 1:
            streak += 1
        else:
            break
    return streak

@router.post("/onboard")
async def onboard_athlete(athlete_id: str = Depends(get_current_athlete)):
    """
    Post-signup hook. It used to seed fake HRV, sleep and a week of sample workouts
    into the new (real) account, which then fed readiness, the coach and the plan as
    if they were the athlete's own data, and duplicated the plan on every call. Real
    data now comes only from the athlete and their connected apps; the endpoint stays
    so existing app versions keep working.
    """
    return {"status": "success", "message": "Athlete onboarded"}



_STATE_CACHE_TTL = 60    # 1 minute — state changes on workout/biometrics saves
_CACHE_TTL = 300         # 5 minutes — profile and zones change rarely


async def _cache_get(key: str) -> dict | None:
    r = get_redis()
    if r is None:
        return None
    try:
        raw = await r.get(key)
        return json.loads(raw) if raw else None
    except Exception:
        logger.debug("[athlete] cache get failed key=%s", key, exc_info=True)
        return None


async def _cache_set(key: str, data: dict) -> None:
    r = get_redis()
    if r is None:
        return
    try:
        await r.setex(key, _CACHE_TTL, json.dumps(data, default=str))
    except Exception:
        logger.debug("[athlete] cache set failed key=%s", key, exc_info=True)


async def _cache_del(key: str) -> None:
    r = get_redis()
    if r is None:
        return
    try:
        await r.delete(key)
    except Exception:
        logger.warning("[athlete] cache delete failed key=%s (stale value until TTL)", key, exc_info=True)


async def _cache_set_state(key: str, data: dict) -> None:
    r = get_redis()
    if r is None:
        return
    try:
        await r.setex(key, _STATE_CACHE_TTL, json.dumps(data, default=str))
    except Exception:
        logger.debug("[athlete] state cache set failed key=%s", key, exc_info=True)


async def _increment_zones_version(athlete_id: str) -> None:
    r = get_redis()
    if r is None:
        return
    try:
        await r.incr(f"zones_version:{athlete_id}")
    except Exception:
        logger.warning("[athlete] zones_version increment failed", exc_info=True)


def _fetch_athlete_name_sync(db, athlete_id: str) -> str | None:
    res = db.table("athletes").select("display_name").eq("id", athlete_id).execute()
    if not res.data:
        return None
    return res.data[0]["display_name"]


def _fetch_latest_tss_sync(db, athlete_id: str) -> dict:
    res = db.table("tss_history").select("*").eq("athlete_id", athlete_id).order("date", desc=True).limit(1).execute()
    return res.data[0] if res.data else {}


def _fetch_latest_bio_sync(db, athlete_id: str) -> dict:
    res = db.table("biometrics").select("*").eq("athlete_id", athlete_id).order("date", desc=True).limit(1).execute()
    return res.data[0] if res.data else {}


# Moved to app.services.athlete_profile (shared with the coach's update_profile tool).
_fetch_latest_weight_kg_sync = fetch_latest_weight_kg_sync
_record_manual_weight_sync = record_manual_weight_sync


def _fetch_profile_weight_sync(db, athlete_id: str) -> float | None:
    """athletes.weight_kg as stored before this update (None when unset)."""
    res = db.table("athletes").select("weight_kg").eq("id", athlete_id).limit(1).execute()
    rows = res.data or []
    raw = rows[0].get("weight_kg") if rows and isinstance(rows[0], dict) else None
    try:
        return float(raw) if raw is not None else None
    except (TypeError, ValueError):  # expected: non-numeric stored weight reads as unset
        return None


def _stored_weight_sync(db, athlete_id: str) -> float | None:
    """The weight the app shows: the newest reading, else the profile value."""
    latest = _fetch_latest_weight_kg_sync(db, athlete_id)
    return latest if latest is not None else _fetch_profile_weight_sync(db, athlete_id)


def _weight_differs(previous: float | None, new: float) -> bool:
    """A real change: more than the column's rounding (0.01 kg) apart, or nothing stored yet."""
    return previous is None or abs(previous - new) >= 0.05


def _fetch_bio_window_sync(db, athlete_id: str) -> list:
    res = (
        db.table("biometrics")
        .select("date,hrv_rmssd,resting_hr")
        .eq("athlete_id", athlete_id)
        .order("date", desc=True)
        .limit(30)
        .execute()
    )
    return list(reversed(res.data or []))


def _fetch_bio_hist_sync(db, athlete_id: str) -> list:
    res = (
        db.table("biometrics")
        .select("date")
        .eq("athlete_id", athlete_id)
        .order("date", desc=True)
        .limit(70)
        .execute()
    )
    return res.data or []


@router.get("/state", response_model=AthleteState)
async def get_athlete_state(athlete_id: str = Depends(get_current_athlete), db = Depends(get_user_db)):
    """
    Returns the athlete's current physiological state including computed CTL, ATL, TSB, and readiness score.
    """
    cached = await _cache_get(f"state:{athlete_id}")
    if cached is not None:
        return cached

    from app.services.time_utils import athlete_local_date

    display_name, tss_row, bio, window_rows, bio_hist_data, local_today = await asyncio.gather(
        run_supabase_call(lambda: _fetch_athlete_name_sync(db, athlete_id)),
        run_supabase_call(lambda: _fetch_latest_tss_sync(db, athlete_id)),
        run_supabase_call(lambda: _fetch_latest_bio_sync(db, athlete_id)),
        run_supabase_call(lambda: _fetch_bio_window_sync(db, athlete_id)),
        run_supabase_call(lambda: _fetch_bio_hist_sync(db, athlete_id)),
        run_supabase_call(lambda: athlete_local_date(db, athlete_id)),
    )

    if display_name is None:
        raise HTTPException(status_code=404, detail="Athlete not found")

    ctl = tss_row.get("ctl") or 0.0
    atl = tss_row.get("atl") or 0.0
    tsb = tss_row.get("tsb") or 0.0

    def _series(field: str) -> np.ndarray:
        vals: list[float] = []
        for r in window_rows:
            v = r.get(field)
            try:
                if v is None:
                    continue
                fv = float(v)
                if fv == 0:
                    continue
                vals.append(fv)
            except Exception:  # expected: skip non-numeric values
                continue
        return np.array(vals, dtype=float) if vals else np.array([], dtype=float)

    hrv_series = _series("hrv_rmssd")
    rhr_series = _series("resting_hr")

    hrv_latest = bio.get("hrv_rmssd")
    rhr_latest = bio.get("resting_hr")

    hrv_z, hrv_base, hrv_sd = (
        compute_z_score(float(hrv_latest), hrv_series[:-1] if len(hrv_series) > 1 else hrv_series, span=7)
        if hrv_latest is not None and len(hrv_series) > 0
        else (None, None, None)
    )
    rhr_z, rhr_base, rhr_sd = (
        compute_z_score(float(rhr_latest), rhr_series[:-1] if len(rhr_series) > 1 else rhr_series, span=7)
        if rhr_latest is not None and len(rhr_series) > 0
        else (None, None, None)
    )

    days_on_platform = _calc_biometrics_streak_days(bio_hist_data)

    state_response = {
        "athlete_id": athlete_id,
        "display_name": display_name,
        "date": local_today,
        "days_on_platform": int(days_on_platform),
        "ctl": ctl,
        "atl": atl,
        "tsb": tsb,
        "hrv_rmssd": bio.get("hrv_rmssd"),
        "hrv_delta_7d": (float(hrv_latest) - float(hrv_base)) if (hrv_latest is not None and hrv_base is not None) else 0.0,
        "hrv_baseline_7d": hrv_base,
        "hrv_sd_7d": hrv_sd,
        "hrv_z": hrv_z,
        "resting_hr": bio.get("resting_hr"),
        "rhr_baseline_7d": rhr_base,
        "rhr_sd_7d": rhr_sd,
        "rhr_z": rhr_z,
        "sleep_hours": bio.get("sleep_duration_min", 0) / 60.0 if bio.get("sleep_duration_min") else None,
        "sleep_score": bio.get("sleep_score"),
        "sleep_debt_min": bio.get("sleep_debt_min"),
        "recovery_score": bio.get("recovery_score"),
        "readiness_score": bio.get("readiness_score") or 0,
        "readiness_label": "Optimal" if (bio.get("readiness_score") or 0) > 70 else "Moderate",
        "readiness_recommendation": "Calculated by Astraphe Intelligence."
    }
    await _cache_set_state(f"state:{athlete_id}", state_response)
    return state_response

@router.get("/metrics")
async def get_athlete_metrics(
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    metrics: str = Query("ctl,atl,tsb", description="Comma-separated metrics to include"),
    athlete_id: str = Depends(get_current_athlete),
    db = Depends(get_user_db)
):
    """Returns computed metrics over a date range."""
    if not start_date or not end_date:
        from app.services.time_utils import athlete_local_date

        today = await asyncio.to_thread(athlete_local_date, db, athlete_id)
        start_date = start_date or (today - timedelta(days=42))
        end_date = end_date or today

    # Paged newest first: a long range passes PostgREST's 1000-row cap.
    tss_rows = await asyncio.to_thread(
        fetch_rows_newest_first,
        lambda: db.table("tss_history")
        .select("date,daily_tss,ctl,atl,tsb")
        .eq("athlete_id", athlete_id)
        .gte("date", start_date.isoformat())
        .lte("date", end_date.isoformat()),
        "date",
    )

    training_load_data = []
    for row in tss_rows:
        d = date.fromisoformat(row["date"])
        training_load_data.append({
            # Keep ISO date for reliable client-side matching, plus a short label for charts.
            "date": row["date"],
            "day": d.strftime("%a"),
            "daily_tss": row.get("daily_tss") or 0,
            "ctl": row["ctl"] or 0,
            "atl": row["atl"] or 0,
            "tsb": row["tsb"] or 0
        })

    return {
        "athlete_id": athlete_id,
        "start_date": start_date,
        "end_date": end_date,
        "trainingLoadData": training_load_data,
        "paceData": [],
        "zoneData": []
    }

@router.get("/profile")
async def get_athlete_profile(
    athlete_id: str = Depends(get_current_athlete),
    db = Depends(get_user_db)
):
    """Fetch current athlete physiological anchors."""
    cached = await _cache_get(f"profile:{athlete_id}")
    if cached is not None:
        latest_weight_kg = await asyncio.to_thread(_fetch_latest_weight_kg_sync, db, athlete_id)
        if latest_weight_kg is not None:
            cached["latest_weight_kg"] = latest_weight_kg
        else:
            cached.pop("latest_weight_kg", None)
        cached["gym_tss_per_hour"] = await asyncio.to_thread(gym_rates, db, athlete_id)
        return cached

    try:
        res = await asyncio.to_thread(
            db.table("athletes").select("*").eq("id", athlete_id).maybe_single().execute
        )
    except Exception:
        logger.exception("[athlete.profile.get] profile load failed")
        raise HTTPException(status_code=500, detail="Failed to load athlete profile")
    if not res or not res.data:
        raise HTTPException(status_code=404, detail="Athlete not found")

    result = athlete_dict_with_hr_zones(res.data)
    latest_weight_kg = await asyncio.to_thread(_fetch_latest_weight_kg_sync, db, athlete_id)
    if latest_weight_kg is not None:
        result["latest_weight_kg"] = latest_weight_kg
    await _cache_set(f"profile:{athlete_id}", result)
    # Planned TSS per hour for strength / mobility (the plan editor's live estimate); not in
    # the profile cache, it has its own (planned_tss_rates).
    result["gym_tss_per_hour"] = await asyncio.to_thread(gym_rates, db, athlete_id)
    return result


def _build_athlete_zones_update(payload: dict) -> dict:
    """
    Map PUT /zones JSON to athletes columns. Never includes `lthr` (GENERATED ALWAYS).
    Client may send `method` (mapped to hr_zone_method) or `lthr` (mapped to threshold_hr).
    Values get the profile's bounds (AthleteProfileUpdate) and sources (max / resting /
    threshold HR entered here are 'manual'), so a bad value is a 422, never stored or a 500.
    """
    if not isinstance(payload, dict):
        return {}
    fields: dict = {}
    method = payload.get("hr_zone_method")
    if method is None:
        method = payload.get("method")
    if method is not None:
        fields["hr_zone_method"] = method
    for k in ("max_hr", "resting_hr"):
        if payload.get(k) is not None:
            fields[k] = payload[k]
    thr = payload.get("lthr")
    if thr is None:
        thr = payload.get("threshold_hr")
    if thr is not None:
        fields["threshold_hr"] = thr
    if not fields:
        return {}
    try:
        validated = AthleteProfileUpdate(**fields).model_dump(exclude_unset=True)
        out = normalize_profile_update(validated)
    except ValidationError as e:  # expected: client input error -> 422
        first = e.errors()[0] if e.errors() else {}
        loc = ".".join(str(x) for x in first.get("loc", ()))
        raise HTTPException(status_code=422, detail=f"{loc}: {first.get('msg', 'invalid value')}".strip(": "))
    except ProfileValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    if out.get("hr_zone_method") is None:
        out.pop("hr_zone_method", None)
    return out


# Fields whose change can move a heart-rate anchor (a 'measured' resting HR source re-reads it).
_HR_TRIGGER_FIELDS = (*HR_ANCHOR_FIELDS, "resting_hr_source")


def _fetch_hr_anchors_sync(db, athlete_id: str) -> dict | None:
    """The profile's heart-rate anchors before an update (None if unreadable: no re-score then)."""
    try:
        res = (
            db.table("athletes").select(",".join(HR_ANCHOR_FIELDS)).eq("id", athlete_id).maybe_single().execute()
        )
        data = res.data if res else None
        return data if isinstance(data, dict) else {}
    except Exception as e:
        logger.warning("[athlete] heart-rate anchor read failed: %r", e, exc_info=True)
        return None


def _rescore_if_hr_anchors_changed(athlete_id: str, before: dict | None, after: dict) -> None:
    """Re-score heart-rate TSS / daily strain in the background when an HR anchor changed."""
    if before is None or not hr_anchors_changed(before, after):
        return
    try:
        schedule_hr_rescore(get_admin_db(), athlete_id)
    except Exception as e:
        # The profile is saved; a reprocess (or the next anchor change) re-scores.
        logger.warning("[athlete] heart-rate rescore scheduling failed: %r", e, exc_info=True)


@router.get("/zones")
async def get_zones(
    athlete_id: str = Depends(get_current_athlete),
    db=Depends(get_user_db),
):
    """Returns the athlete's current HR zone definitions."""
    cached = await _cache_get(f"zones:{athlete_id}")
    if cached is not None:
        return cached

    res = await asyncio.to_thread(
        db.table("athletes")
        .select("lthr, threshold_hr, max_hr, resting_hr, hr_zone_method")
        .eq("id", athlete_id)
        .maybe_single()
        .execute
    )
    athlete = (res.data if res else None) or {}
    zones = get_athlete_zones(athlete)
    result = {
        "zones": [
            {"zone": z.zone, "name": z.name, "min_bpm": z.min_bpm, "max_bpm": z.max_bpm}
            for z in zones
        ],
        "anchors": {
            "lthr": athlete.get("lthr") or athlete.get("threshold_hr"),
            "max_hr": athlete.get("max_hr"),
            "resting_hr": athlete.get("resting_hr"),
            "method": athlete.get("hr_zone_method") or "lthr",
        },
    }
    await _cache_set(f"zones:{athlete_id}", result)
    return result


@router.put("/zones")
async def update_zones(
    payload: dict,
    athlete_id: str = Depends(get_current_athlete),
    db=Depends(get_user_db),
):
    """Update HR zone anchors. method / hr_zone_method: 'lthr' | 'hrr' | 'max_hr' ('max_hr_percent' aliases to 'max_hr')."""
    update = _build_athlete_zones_update(payload)
    if not update:
        raise HTTPException(status_code=400, detail="No valid fields provided")
    hr_before = await asyncio.to_thread(_fetch_hr_anchors_sync, db, athlete_id)
    try:
        update_res = await asyncio.to_thread(
            db.table("athletes").update(update).eq("id", athlete_id).execute
        )
    except Exception as e:
        logger.exception("[athlete.zones.put] update failed: %r", e)
        raise HTTPException(status_code=500, detail="Failed to update zones")
    if getattr(update_res, "data", None) == []:
        raise HTTPException(status_code=403, detail="Zones update was not permitted")
    if hr_before is not None:
        _rescore_if_hr_anchors_changed(athlete_id, hr_before, {**hr_before, **update})
    await _cache_del(f"zones:{athlete_id}")
    await _increment_zones_version(athlete_id)
    # Profile cache, coach context and the Body payloads (body_version).
    await invalidate_athlete_caches(athlete_id, profile=True)
    return {"status": "updated", "fields": list(update.keys())}


@router.patch("/profile")
async def update_athlete_profile(
    payload: AthleteProfileUpdate,
    request: Request,
    athlete_id: str = Depends(get_current_athlete),
    db = Depends(get_user_db),
    user_email: str | None = Depends(get_current_user_email),
):
    """
    Update athlete physiological anchors (e.g., FTP, max HR).
    A change to FTP, threshold pace or units is recorded in the anchor history from today and
    re-scores workouts from today on (earlier ones keep the values they were done at).
    """
    update_data = payload.model_dump(exclude_unset=True)
    if not update_data:
        raise HTTPException(status_code=400, detail="No fields provided for update")
    if payload.date_of_birth is not None and age_band(payload.date_of_birth) == "under_minimum":
        # Under 13: not eligible. Nothing is saved and the account is deleted (an account
        # with a 13+ date on file must have signed in recently; see reject_under_minimum_age).
        from app.models.consent import parse_dob
        from app.routers.consents import reject_under_minimum_age

        admin = get_admin_db()
        try:
            res = await asyncio.to_thread(
                admin.table("athletes").select("date_of_birth").eq("id", athlete_id).limit(1).execute
            )
            rows = getattr(res, "data", None) or []
            stored_dob = parse_dob(rows[0].get("date_of_birth")) if rows else None
        except Exception:
            logger.warning("[athlete.profile.patch] stored date of birth read failed", exc_info=True)
            raise HTTPException(status_code=503, detail="Couldn't check your account. Try again.")
        raise await reject_under_minimum_age(request, admin, athlete_id, stored_dob)

    try:
        update_data = normalize_profile_update(update_data)
    except ProfileValueError as e:
        raise HTTPException(status_code=422, detail=str(e))

    # A weight only counts as a new weigh-in when it differs from the stored one (the newest
    # reading, else the profile value, read before this update): Personal info used to send
    # the weight with every save, so a name change added a reading for today.
    new_weight = update_data.get("weight_kg")
    weight_changed = False
    if isinstance(new_weight, (int, float)) and new_weight > 0:
        try:
            previous_weight = await asyncio.to_thread(_stored_weight_sync, db, athlete_id)
        except Exception as e:
            logger.warning("[athlete.profile.patch] previous weight lookup failed: %r", e, exc_info=True)
            previous_weight = None
        weight_changed = _weight_differs(previous_weight, float(new_weight))

    hr_before = None
    if any(k in update_data for k in _HR_TRIGGER_FIELDS):
        hr_before = await asyncio.to_thread(_fetch_hr_anchors_sync, db, athlete_id)

    # Note: supabase-py/postgrest does not always support chaining `.select()` after `.update()`
    # across versions. We do a follow-up SELECT to return the updated row consistently.
    try:
        update_res = await asyncio.to_thread(
            db.table("athletes")
            .update(update_data)
            .eq("id", athlete_id)
            .execute
        )
    except Exception as e:
        logger.exception("[athlete.profile.patch] update failed: %r", e)
        raise HTTPException(status_code=500, detail="Failed to update athlete profile")

    # If RLS blocks the update, some clients won't raise but data may be empty.
    if getattr(update_res, "data", None) == []:
        raise HTTPException(status_code=403, detail="Profile update was not permitted")
    if "timezone_offset_min" in update_data:
        # "Today" below (measured RHR, anchor history) must use the new offset.
        await invalidate_timezone_offset(athlete_id)
    if "display_name" in update_data:
        # The AI identifier scrub caches names per process (other workers catch up in 10 min).
        identifier_scrub.forget_athlete(athlete_id)

    try:
        fresh = await asyncio.to_thread(
            db.table("athletes").select("*").eq("id", athlete_id).single().execute
        )
    except Exception as e:
        logger.exception("[athlete.profile.patch] fetch after update failed: %r", e)
        raise HTTPException(status_code=500, detail="Updated profile but failed to re-fetch")

    if not getattr(fresh, "data", None):
        logger.error("[athlete.profile.patch] re-fetch after update returned no row")
        raise HTTPException(status_code=500, detail="Updated profile but could not load updated record")

    if update_data.get("resting_hr_source") == "measured":
        from app.services.hr_anchors import refresh_measured_resting_hr

        try:
            today = await asyncio.to_thread(athlete_local_date, db, athlete_id)
            rhr = await asyncio.to_thread(refresh_measured_resting_hr, db, athlete_id, today)
            if rhr is not None:
                fresh.data["resting_hr"] = rhr
        except Exception as e:
            # Saved as 'measured'; the next synced day sets the value.
            logger.warning("[athlete.profile.patch] measured resting HR refresh failed: %r", e, exc_info=True)

    if weight_changed:
        try:
            await asyncio.to_thread(_record_manual_weight_sync, db, athlete_id, float(new_weight))
            await _cache_del(f"state:{athlete_id}")
        except Exception as e:
            # The profile is saved; a failed reading only means the old scale value still shows.
            logger.warning("[athlete.profile.patch] manual weight reading failed: %r", e, exc_info=True)

    if any(k in update_data for k in ANCHOR_FIELDS):
        try:
            admin = get_admin_db()
            today = await asyncio.to_thread(athlete_local_date, admin, athlete_id)
            await asyncio.to_thread(record_anchor_change, admin, athlete_id, fresh.data, today)
            spawn_background(asyncio.to_thread(rescore_and_rebuild, admin, athlete_id, today))
        except Exception as e:
            # The profile is saved; history / re-scoring catch up on the next change.
            logger.warning("[athlete.profile.patch] anchor history update failed: %r", e, exc_info=True)

    # Heart-rate anchors aren't dated: a change re-scores HR-based TSS and daily strain over
    # the whole history (in the background; FTP / pace above are untouched by this).
    _rescore_if_hr_anchors_changed(athlete_id, hr_before, fresh.data)

    await _cache_del(f"zones:{athlete_id}")
    await _increment_zones_version(athlete_id)
    # Profile cache, coach context and the Body payloads (body_version: the weight screen),
    # which otherwise showed the old values for up to 10 minutes.
    await invalidate_athlete_caches(athlete_id, profile=True)

    # Sync marketing opt-in/out with Resend whenever privacy_settings.marketing changes.
    new_privacy = update_data.get("privacy_settings") or {}
    if user_email and "marketing" in new_privacy:
        await sync_marketing_contact(user_email, bool(new_privacy["marketing"]))

    return {
        "status": "success",
        "message": "Profile updated successfully",
        "updated_fields": update_data,
        "profile": athlete_dict_with_hr_zones(fresh.data),
    }


@router.delete("")
async def delete_athlete_account(
    athlete_id: str = Depends(get_current_athlete),
    auth_user = Depends(get_recently_authenticated_user),
    db = Depends(get_user_db),
    admin_db = Depends(get_admin_db)
):
    """
    Permanently delete the account and all its data.

    The token must belong to a session GoTrue still knows (not signed out or revoked)
    that was signed in within the last 10 minutes; otherwise 401 with
    REAUTH_REQUIRED_DETAIL and the app asks for the password or an emailed code first.

    Order matters: deleting the auth user cascades to the athlete row and everything
    keyed on it (every public table, premium_requests and push_tokens included), so it's
    one step that either happens or doesn't. (Deleting the athlete first left an orphaned
    login that got 404s whenever the auth delete failed.) Provider grants are revoked first
    (WHOOP and Strava, plus whatever revoke_provider_grants or a registered ProviderHook
    covers, e.g. an official Garmin connection). After the
    auth delete, the address is removed from the Resend audience, the files the cascade
    can't reach (activity-streams/{athlete_id}/, coach-uploads/coach/{user_id}/) and every
    cached key for the athlete are removed.

    None of that third-party clean-up can fail the request: whatever a provider, Resend or
    Storage couldn't do now is queued in account_cleanup_jobs and retried
    (services/cleanup_queue.py).
    """
    from app.services.account_deletion import (
        clear_account_caches,
        delete_resend_contact,
        delete_storage_objects_or_queue,
        deregister_providers,
    )

    res = await asyncio.to_thread(
        db.table("athletes").select("user_id").eq("id", athlete_id).maybe_single().execute
    )
    if not res or not res.data:
        raise HTTPException(status_code=404, detail="Athlete not found")
    user_id = res.data["user_id"]
    if user_id != auth_user.id:
        # get_current_athlete and GoTrue disagree about who this is: refuse.
        raise HTTPException(status_code=403, detail="Couldn't confirm this account. Sign in again.")
    from app.dependencies import _athlete_ids, invalidate_user_config

    _athlete_ids.pop(user_id, None)  # this process's user -> athlete cache

    # A web (Stripe) subscription ends with the account (Subscription Terms Section 5):
    # renewals stop before the user is deleted (or the deletion stops), and the
    # subscriptions are cancelled once it is. Apple subscriptions can't be cancelled by us.
    from app.services import stripe_billing

    try:
        web_subscriptions = await stripe_billing.stop_renewals_for_deletion(admin_db, user_id)
    except stripe_billing.BillingError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail)

    revoked = await deregister_providers(admin_db, athlete_id)
    if revoked:
        logger.info("[athlete.delete] provider revocation athlete_id=%s: %s", athlete_id, revoked)

    try:
        await asyncio.to_thread(admin_db.auth.admin.delete_user, user_id)
    except Exception as e:
        logger.exception("[athlete.delete] auth delete failed user_id=%s: %r", user_id, e)
        raise HTTPException(status_code=500, detail="Couldn't delete the account. Please try again.")
    await invalidate_user_config(user_id)  # before the slower cleanup below
    if web_subscriptions:
        cancelled = await stripe_billing.finish_cancellations_after_deletion(web_subscriptions)
        logger.info("[athlete.delete] cancelled %s web subscription(s) user_id=%s", cancelled, user_id)

    # Normally already gone via ON DELETE CASCADE; make sure.
    try:
        await asyncio.to_thread(admin_db.table("athletes").delete().eq("id", athlete_id).execute)
    except Exception as e:
        logger.warning("[athlete.delete] athlete row cleanup failed athlete_id=%s: %r", athlete_id, e, exc_info=True)
    email = getattr(auth_user, "email", None)
    if isinstance(email, str):
        await delete_resend_contact(admin_db, email)  # marketing audience; queued if Resend is down
    removed = await asyncio.to_thread(delete_storage_objects_or_queue, admin_db, athlete_id, user_id)
    logger.info("[athlete.delete] storage cleanup athlete_id=%s: %s", athlete_id, removed)
    await clear_account_caches(athlete_id, user_id)
    return {"status": "success", "message": "Account deleted successfully"}
