import logging

from fastapi import APIRouter, HTTPException, Depends, BackgroundTasks, Query
from app.core.body_cache import LIST_TTL, bump_body_cache_sync, get_cached_sync, set_cached_sync
from app.core.cache_invalidation import invalidate_athlete_caches
from app.models.workout import ClientWorkoutPayload, WorkoutUpdatePayload
from app.services.algorithms import compute_tss_power
from app.services.day_strain import workout_row_strain_fields
from app.services.hr_activity_detection import dismiss_detection
from app.services.workout_tss import recomputed_tss_for_edit
from app.services.processing import (
    HR_DETECTED_SOURCE,
    _refresh_daily_strain_for_instant_sync,
    normalize_sport,
    process_and_save_workout,
    pmc_since_for_instants,
    recalculate_tss_history,
)
from app.dependencies import action_rate_limit, get_current_athlete, get_user_db
from app.routers.training_plans import require_plan_premium
from app.services.coach_workout_data import WORKOUT_LIST_COLUMNS, fetch_athlete_ftp
from datetime import datetime, timezone, timedelta
from typing import Optional
from uuid import UUID

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/workouts", tags=["Workouts"])

_WORKOUT_LIST_COLUMNS = WORKOUT_LIST_COLUMNS

def _parse_dt(v):
    if v is None:
        return None
    if isinstance(v, datetime):
        return v
    # Supabase returns ISO strings
    if isinstance(v, str):
        try:
            # Accept "Z"
            if v.endswith("Z"):
                v = v[:-1] + "+00:00"
            return datetime.fromisoformat(v)
        except Exception:  # expected: unparseable timestamp -> None
            return None
    return None

def _duration_secs(row: dict) -> int | None:
    """
    Compute duration in seconds from the most reliable available fields.
    Preference order:
    - explicit duration fields (if present)
    - ended_at - started_at
    """
    for k in ("duration_secs", "duration_seconds"):
        if k in row and row.get(k) is not None:
            try:
                val = int(row.get(k))
                if val >= 0:
                    return val
            except Exception:  # expected: non-numeric duration, try the next field
                pass
    start = _parse_dt(row.get("started_at"))
    end = _parse_dt(row.get("ended_at"))
    if start and end:
        # Ensure both aware/naive match
        if start.tzinfo is None and end.tzinfo is not None:
            start = start.replace(tzinfo=timezone.utc)
        if end.tzinfo is None and start.tzinfo is not None:
            end = end.replace(tzinfo=timezone.utc)
        secs = int((end - start).total_seconds())
        return max(0, secs)
    return None

def _iso_or_none(v: datetime | None) -> str | None:
    return v.isoformat() if v else None

def _clean_optional_title(v: str | None) -> str | None:
    if v is None:
        return None
    stripped = v.strip()
    return stripped or None

def _workout_update_data(payload: WorkoutUpdatePayload, existing: dict) -> dict:
    fields = payload.model_fields_set
    update_data: dict = {}

    if "workout_type" in fields:
        if not payload.workout_type:
            raise HTTPException(status_code=400, detail="sport is required when provided")
        update_data["sport"] = normalize_sport(payload.workout_type)

    if "title" in fields:
        update_data["title"] = _clean_optional_title(payload.title)

    scalar_fields = {
        "distance_m": "distance_m",
        "average_power": "avg_power_w",
        "normalized_power": "norm_power_w",
        "average_hr": "avg_hr",
        "max_hr": "max_hr",
        "avg_pace_sec_km": "avg_pace_sec_km",
        "tss": "tss",
        "hr_zone_0_pct": "hr_zone_0_pct",
        "hr_zone_1_pct": "hr_zone_1_pct",
        "hr_zone_2_pct": "hr_zone_2_pct",
        "hr_zone_3_pct": "hr_zone_3_pct",
        "hr_zone_4_pct": "hr_zone_4_pct",
        "hr_zone_5_pct": "hr_zone_5_pct",
    }
    for field_name, column_name in scalar_fields.items():
        if field_name in fields:
            update_data[column_name] = getattr(payload, field_name)

    if "rpe" in fields:
        # The athlete's own value (null clears it, and strain falls back to its estimate).
        # A clear stays the athlete's choice: rpe_source 'user' with no rpe, so a later
        # Strava / Garmin re-sync doesn't fill the vendor's value back in.
        update_data["rpe"] = payload.rpe
        update_data["rpe_source"] = "user"

    start = payload.start_time if "start_time" in fields else _parse_dt(existing.get("started_at"))
    ended = payload.ended_at if "ended_at" in fields else _parse_dt(existing.get("ended_at"))
    duration = payload.duration_seconds if "duration_seconds" in fields else _duration_secs(existing)

    if duration is not None:
        try:
            duration = int(duration)
        except (TypeError, ValueError):  # expected: re-raised as 400
            raise HTTPException(status_code=400, detail="duration_seconds must be an integer")
        if duration < 0:
            raise HTTPException(status_code=400, detail="duration_seconds cannot be negative")

    if "start_time" in fields:
        if start is None:
            raise HTTPException(status_code=400, detail="started_at is invalid")
        update_data["started_at"] = _iso_or_none(start)

    if "duration_seconds" in fields:
        update_data["duration_seconds"] = duration

    if "ended_at" in fields:
        update_data["ended_at"] = _iso_or_none(ended)

    if (("start_time" in fields) or ("duration_seconds" in fields)) and start and duration is not None:
        ended = start + timedelta(seconds=duration)
        update_data["ended_at"] = ended.isoformat()
    elif (("start_time" in fields) or ("ended_at" in fields)) and start and ended:
        update_data["duration_seconds"] = max(0, int((ended - start).total_seconds()))

    return update_data

# Editing any of these changes the workout's strain (heart-rate + neuromuscular load).
_STRAIN_INPUT_COLUMNS = frozenset(
    {"sport", "rpe", "duration_seconds", "started_at", "ended_at"}
    | {f"hr_zone_{z}_pct" for z in range(0, 6)}
)

# Editing any of these can change TSS or the day it counts on, so the PMC (CTL/ATL/TSB)
# history is rebuilt. RPE, title and the like never affect TSS: an RPE tap only refreshes
# that day's strain instead of re-upserting the athlete's whole PMC history.
_TSS_INPUT_COLUMNS = frozenset(
    {
        "tss", "sport", "duration_seconds", "started_at", "ended_at",
        "avg_power_w", "norm_power_w", "avg_hr", "max_hr", "distance_m", "avg_pace_sec_km",
    }
    | {f"hr_zone_{z}_pct" for z in range(0, 6)}
)

# Per-athlete cap on workout writes (PATCH / POST): each one queues strain / PMC recomputes.
WORKOUT_WRITES_PER_MINUTE = 30
_workout_write_limit = action_rate_limit(
    "workout_write", WORKOUT_WRITES_PER_MINUTE, 60, "Too many workout changes. Try again in a minute."
)


def _patch_refresh_days(existing: dict, updated: dict) -> set:
    """Start instants whose (local) day needs its strain refreshed."""
    instants = set()
    for row in (existing, updated):
        started = _parse_dt(row.get("started_at"))
        if started:
            instants.add(started)
    return instants

@router.get("")
def get_workouts(
    limit: int = Query(20, ge=1, le=200),
    before: Optional[datetime] = Query(None, description="Only workouts that started before this instant (older pages)"),
    athlete_id: str = Depends(get_current_athlete),
    db = Depends(get_user_db)
):
    """Past workouts, newest first. ``before`` pages back through history (the app used to stop
    at the newest 200, so older weeks and months showed nothing)."""
    # The newest page is fetched on every app start; cached in Redis (body_version).
    cache_name = f"workouts:{limit}" if before is None else None
    if cache_name:
        cached = get_cached_sync(athlete_id, cache_name)
        if cached is not None:
            return cached
    q = (
        db.table("workouts")
        .select(_WORKOUT_LIST_COLUMNS)
        .eq("athlete_id", athlete_id)
    )
    if before is not None:
        if before.tzinfo is None:
            before = before.replace(tzinfo=timezone.utc)
        q = q.lt("started_at", before.isoformat())
    res = q.order("started_at", desc=True).limit(limit).execute()
    # Pieces of another source's recording (duplicate_of) are inside that workout already.
    rows = [r for r in (res.data or []) if not r.get("duplicate_of")]
    # Add a computed duration_secs for the mobile app + any clients expecting it.
    for r in rows:
        d = _duration_secs(r)
        if d is not None:
            r["duration_secs"] = d
        # The recording device ("Forerunner 965") for "Garmin [device]" attribution; Garmin
        # names manual activities "unknown", which is no device.
        if "device_name" in r:
            name = r["device_name"]
            r["device_name"] = name.strip() if isinstance(name, str) and name.strip().lower() not in ("", "unknown") else None
    if cache_name:
        set_cached_sync(athlete_id, cache_name, rows, LIST_TTL)
    return rows

@router.post("", dependencies=[Depends(_workout_write_limit)])
async def ingest_workout(
    payload: ClientWorkoutPayload,
    background_tasks: BackgroundTasks, 
    athlete_id: str = Depends(get_current_athlete), 
    db = Depends(get_user_db)
):
    """Save a new workout before answering (so the app's refetch right after sees it); the
    fitness history, day strain and coach debrief still run in the background."""
    # Whoever posts here is the athlete: their RPE is theirs (a vendor value never replaces it).
    payload.rpe_source = "user" if payload.rpe is not None else None
    # Was queued as a background task, so the app's refetch raced the insert and a logged
    # activity only appeared after a reload. process_and_save_workout spawns its slow parts.
    workout_id = await process_and_save_workout(payload, athlete_id, db)
    return {"status": "success", "message": "Workout saved.", "workout_id": str(workout_id) if workout_id else None}

@router.patch("/{workout_id}", dependencies=[Depends(_workout_write_limit)])
def update_workout(
    workout_id: UUID,
    payload: WorkoutUpdatePayload,
    background_tasks: BackgroundTasks,
    athlete_id: str = Depends(get_current_athlete),
    db = Depends(get_user_db),
):
    """
    Update editable scalar fields for an existing workout.

    Integration identity, raw payloads, streams, laps, and source bookkeeping are intentionally
    not patchable here so imported activity detail remains attached to the workout.
    """
    workout_id = str(workout_id)  # a non-UUID id is a 422, not a 500
    try:
        existing_res = (
            db.table("workouts")
            .select("*")
            .eq("id", workout_id)
            .eq("athlete_id", athlete_id)
            .maybe_single()
            .execute()
        )
        existing = existing_res.data if existing_res else None
        if not existing:
            raise HTTPException(status_code=404, detail="Workout not found")

        update_data = _workout_update_data(payload, existing)
        if not update_data:
            raise HTTPException(status_code=400, detail="No editable workout fields provided")
        if existing.get("source") == HR_DETECTED_SOURCE:
            # Editing a heart-rate detection confirms it: it becomes the athlete's own
            # workout, which re-detection never overwrites or removes.
            update_data["source"] = "manual"
            update_data["primary_source"] = "manual"
        if _STRAIN_INPUT_COLUMNS & update_data.keys():
            # Strain is server-computed only, from the row as it will be saved.
            update_data.update(workout_row_strain_fields({**existing, **update_data}))
        # TSS follows an edited duration / power / zones (unless the edit sets TSS itself).
        new_tss = recomputed_tss_for_edit(db, athlete_id, existing, update_data)
        if new_tss is not None:
            update_data["tss"] = new_tss

        # --- Edited columns are recorded so a provider re-sync doesn't undo them
        # (processing._drop_user_edited_fields). RPE has its own rule (rpe_source). ---
        edited = set(existing.get("user_edited_fields") or [])
        edited |= set(_workout_update_data(payload, existing)) - {"rpe", "rpe_source"}
        if new_tss is not None:
            edited.add("tss")
        if edited & (_STRAIN_INPUT_COLUMNS - {"rpe"}):
            edited |= {"strain_score", "strain_load_cv", "strain_load_nm"}
        update_data["user_edited_fields"] = sorted(edited)
        # --- end edited columns ---

        updated_res = (
            db.table("workouts")
            .update(update_data)
            .eq("id", workout_id)
            .eq("athlete_id", athlete_id)
            .execute()
        )
        updated = (updated_res.data or [None])[0] if updated_res else None
        if not updated:
            refetch = (
                db.table("workouts")
                .select("*")
                .eq("id", workout_id)
                .eq("athlete_id", athlete_id)
                .maybe_single()
                .execute()
            )
            updated = refetch.data if refetch else None
        if not updated:
            raise HTTPException(status_code=500, detail="Failed to update workout")

        duration = _duration_secs(updated)
        if duration is not None:
            updated["duration_secs"] = duration

        changed = update_data.keys()
        if _TSS_INPUT_COLUMNS & changed:
            background_tasks.add_task(
                recalculate_tss_history,
                athlete_id,
                db,
                since=pmc_since_for_instants(existing.get("started_at"), updated.get("started_at")),
            )
        if (_TSS_INPUT_COLUMNS | _STRAIN_INPUT_COLUMNS) & changed:
            for day in _patch_refresh_days(existing, updated):
                background_tasks.add_task(_refresh_daily_strain_for_instant_sync, db, athlete_id, day)
        # After the recomputes (background tasks run in order): drop the cached state
        # card, coach context and this athlete's workout detail/zones.
        bump_body_cache_sync(athlete_id)  # before responding: the app refetches the list right away
        background_tasks.add_task(invalidate_athlete_caches, athlete_id, workouts=True)

        return {"status": "success", "workout": updated}
    except HTTPException:
        raise
    except Exception:
        logger.exception(
            "[workouts] Failed to update workout %s", workout_id, extra={"workout_id": str(workout_id)}
        )
        raise HTTPException(status_code=500, detail="Failed to update workout")

@router.delete("/{workout_id}")
def delete_workout(
    workout_id: str,
    background_tasks: BackgroundTasks,
    athlete_id: str = Depends(get_current_athlete),
    db = Depends(get_user_db),
):
    """
    Delete a workout by its UUID id.
    RLS policy will also enforce athlete scoping via the user's JWT.
    Someone else's workout (or a malformed id) is 404, the same as a missing one.
    """
    try:
        UUID(workout_id)
    except ValueError:  # expected: malformed id is a 404
        raise HTTPException(status_code=404, detail="Workout not found")
    try:
        existing = (
            db.table("workouts")
            .select("id, started_at, ended_at, duration_seconds, source")
            .eq("id", workout_id)
            .eq("athlete_id", athlete_id)
            .maybe_single()
            .execute()
        )
        # maybe_single() returns None (not a response with data=None) when no row
        # matches, which used to surface as a 500.
        if not existing or not existing.data:
            raise HTTPException(status_code=404, detail="Workout not found")

        db.table("workouts").delete().eq("id", workout_id).eq("athlete_id", athlete_id).execute()
        if existing.data.get("source") == HR_DETECTED_SOURCE:
            # Not a workout after all: don't detect this window again on the next sync.
            # Best effort: the delete has happened, so its TSS / strain refresh below
            # must still run and the client must not see a failure.
            try:
                dismiss_detection(db, athlete_id, existing.data)
            except Exception:
                logger.warning(
                    "[workouts] Failed to record dismissed detection for workout %s",
                    workout_id,
                    exc_info=True,
                    extra={"workout_id": workout_id},
                )
        # Like PATCH: the deleted TSS must leave CTL/ATL/TSB and that day's strain
        # (a deleted duplicate otherwise kept counting until some later sync).
        background_tasks.add_task(
            recalculate_tss_history, athlete_id, db, since=pmc_since_for_instants(existing.data.get("started_at"))
        )
        for day in _patch_refresh_days(existing.data, existing.data):
            background_tasks.add_task(_refresh_daily_strain_for_instant_sync, db, athlete_id, day)
        bump_body_cache_sync(athlete_id)  # before responding: the app refetches the list right away
        background_tasks.add_task(invalidate_athlete_caches, athlete_id, workouts=True)
        return {"status": "success", "deleted_id": workout_id}
    except HTTPException:
        raise
    except Exception:
        logger.exception("[workouts] Failed to delete workout %s", workout_id, extra={"workout_id": workout_id})
        raise HTTPException(status_code=500, detail="Failed to delete workout")

@router.post("/calculate-tss")
async def process_workout(
    payload: ClientWorkoutPayload,
    athlete_id: str = Depends(get_current_athlete),
    db=Depends(get_user_db),
):
    if payload.workout_type.lower() == "cycling":
        if not payload.normalized_power:
            raise HTTPException(status_code=400, detail="Normalized power is required for cycling TSS.")
        ftp = payload.ftp_at_time or fetch_athlete_ftp(db, athlete_id)
        if not ftp:
            raise HTTPException(status_code=400, detail="Set your FTP to calculate cycling TSS.")
        tss = compute_tss_power(payload.duration_seconds, payload.normalized_power, ftp)
        return {"status": "success", "message": "Workout processed", "data": {"calculated_tss": tss}}
    raise HTTPException(status_code=400, detail="Not implemented.")

# --- Planned session for a recorded workout ----------------------------------------------


@router.get("/{workout_id}/plan-link", dependencies=[Depends(require_plan_premium)])
def workout_plan_link(
    workout_id: UUID,
    athlete_id: str = Depends(get_current_athlete),
    db=Depends(get_user_db),
):
    """The planned session this workout completes (if any), sessions within two days, and a
    suggestion. Training plans are premium, so free accounts get the premium 403."""
    from app.services import plan_matching

    try:
        return plan_matching.candidates_for_workout(db, athlete_id, str(workout_id))
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
