"""Garmin Connect Developer Program (official API) data ingestion: push and ping notifications.

Garmin posts notifications to the webhook routes in ``routers/sync.py``. A body is a JSON
object keyed by summary type (``{"dailies": [...], "sleeps": [...]}``); each entry is the
summary itself (push) or a ``callbackURL`` we fetch with the user's OAuth2 bearer token
(ping). Activity files always come as pings. Payload formats, delivery rules and limits:
see Garmin developer docs (private).

Each summary type goes through the same save paths as the ``garminconnect`` poll
(``services/garmin.py``), with source ``'garmin'``, so canonical merge and dedupe treat the
data the same way. Every Garmin row written here is marked ``via_garmin_api`` (what an
official disconnect purges). Types nothing in Astraphe AI reads yet are acknowledged and not
stored. SpO2 during sleep comes on ``sleeps`` or, as a fallback, ``pulseOx``; skin
temperature change comes on ``skinTemp``. Account events (deregistrations, permission changes) belong to ``garmin_official``.

Privacy: log lines carry counts, summary types and ids only. Never log payload health
values (heart rate, sleep, weight, HRV, location).

Every write is an idempotent upsert keyed by Garmin ids or (athlete, source, date), so a
redelivered or re-pinged summary changes nothing.
"""
from __future__ import annotations

import asyncio
import bisect
import logging
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

import httpx

from app.config import settings
from app.models.biometrics import DailyBiometrics
from app.models.workout import MAX_DURATION_SECONDS, WorkoutPayload
from app.services import garmin as garmin_svc
from app.services import garmin_official
from app.services.processing import process_and_save_biometrics, process_and_save_workout

logger = logging.getLogger(__name__)

PROVIDER = garmin_svc.PROVIDER  # 'garmin'
API_MARKER = "via_garmin_api"

ACTIVITY_TYPES = ("activities", "manuallyUpdatedActivities")
DETAIL_TYPE = "activityDetails"
FILE_TYPE = "activityFiles"
PULSE_OX_TYPES = ("pulseOx", "pulseox")  # Garmin uses both spellings
HEALTH_TYPES = ("dailies", "sleeps", "hrv", "bodyComps", "skinTemp", *PULSE_OX_TYPES)
HANDLED_TYPES = (*ACTIVITY_TYPES, DETAIL_TYPE, FILE_TYPE, *HEALTH_TYPES)
# Acknowledged, deliberately not stored (the poll never stored them; no reader).
IGNORED_TYPES = (
    "epochs", "stressDetails", "userMetrics", "respiration", "allDayRespiration",
    "healthSnapshot", "bloodPressures", "moveIQActivities", "menstrualCycleTracking",
    "solarIntensity",
)
# Account events belong to the connection code (garmin_official), not data ingestion.
ACCOUNT_EVENT_TYPES = ("deregistrations", "userPermissionsChange")

# Summary types request_backfill accepts (Health API + Activity API names).
BACKFILL_TYPES = frozenset({
    "dailies", "epochs", "sleeps", "bodyComps", "stressDetails", "userMetrics", "pulseOx",
    "respiration", "healthSnapshot", "hrv", "bloodPressures", "skinTemp",
    "activities", "activityDetails",
})
# Longest range one backfill request may cover; longer ranges are split.
BACKFILL_MAX_WINDOW = timedelta(days=30)

MAX_CALLBACK_JSON_BYTES = 16 * 1024 * 1024
MAX_CALLBACK_FIT_BYTES = garmin_svc.MAX_FIT_BYTES
CALLBACK_TIMEOUT_S = 30.0

# Ping callback fetch: retries for transient failures (timeouts, 429, 5xx). A failure
# after the 200 is final (Garmin doesn't redeliver an acknowledged notification).
CALLBACK_RETRY_DELAYS_S = (2.0, 10.0)

# Activity file types we store (anything else is acknowledged and skipped).
ACTIVITY_FILE_TYPES = ("FIT", "TCX", "GPX")
# save_activity_file outcomes.
FILE_SAVED = "saved"
FILE_DROPPED = "dropped"  # nothing to store, or the URL is gone: not retried
FILE_WAIT = "wait"  # the activity isn't stored yet: kept and retried
FILE_RETRY = "retry"  # download failed for a passing reason (or no download slot): retried

# A device activity's debrief waits for its details / file (zones, TSS, laps); if neither
# comes, a durable delayed job (garmin_official_jobs, kind debrief) sends it this long
# after the summary anyway. The in-process timer is only the fallback when that job
# couldn't be stored.
DEBRIEF_FALLBACK_DELAY_S = 120.0

# Power samples: each value holds until the next sample; a longer gap (a pause) adds 1 s.
POWER_FILL_MAX_S = 20

# All-day heart rate: dailies carry finer samples; the poll path stores Garmin Connect's
# 2-minute averages, which detection and day strain are tuned for.
HR_BUCKET_SEC = 120

# A night's SpO2 from pulseOx needs at least this many in-window samples (1 per minute)
# and this share of the night's minutes: a partial chunk (a summary that ends at midnight,
# a split delivery) would store a partial average that the rest of the night can't correct.
MIN_SLEEP_SPO2_SAMPLES = 10
MIN_SLEEP_SPO2_COVERAGE = 0.8


class GarminBackfillDisabled(RuntimeError):
    """request_backfill was called while GARMIN_BACKFILL_ENABLED is false."""


class GarminCallbackRejected(ValueError):
    """A ping callbackURL that isn't an https URL on an allowed Garmin host."""


class GarminNoAccessToken(RuntimeError):
    """A ping needs a bearer token and none is available right now (the entry is retried)."""


# --------------------------------------------------------------------------
# Users and tokens
# --------------------------------------------------------------------------

async def get_garmin_user(db: Any, garmin_user_id: Any) -> dict[str, Any] | None:
    """``{"athlete_id", "access_token", "connection_id", "granted_permissions"}`` for an
    official (oauth2) Garmin user id, or None when not linked.
    ``connection_id`` is the connection generation the notification is processed against:
    every write re-checks it (``_may_write``), so a disconnect, reconnect or permission
    withdrawal mid-batch stops the batch.

    The access token is refreshed when it expires soon. It is None when the refresh isn't
    possible right now (another replica mid-refresh, a network error, or Garmin answering
    ``invalid_grant``): push entries need no token and still go in, a ping entry fails
    (retried by the webhook job) and an activity file is kept for a retry. One
    ``invalid_grant`` doesn't drop the notification: whether the grant is really gone is
    the refresh sweep's call (circuit breaker, confirmation after a day), and a
    deregistration notification or the sweep's disconnect purges what was stored.
    """
    if garmin_user_id in (None, ""):
        return None
    row = await asyncio.to_thread(garmin_official.load_connection_by_garmin_user, db, str(garmin_user_id))
    if not row or not row.get("athlete_id"):
        return None
    try:
        token = await garmin_official.get_valid_access_token(db, row["athlete_id"], row)
    except garmin_official.GarminTokenRevoked:
        logger.info("[garmin.ingest] refresh rejected (invalid_grant); pushes only athlete_id=%s", row["athlete_id"])
        token = None
    except Exception as exc:  # noqa: BLE001 - pushes still go in without a token
        logger.warning("[garmin.ingest] token refresh failed athlete_id=%s error=%s", row["athlete_id"], type(exc).__name__)
        token = None
    return {
        "athlete_id": row["athlete_id"],
        "access_token": token,
        "connection_id": row.get("connection_id"),
        "granted_permissions": row.get("granted_permissions"),
        # When the connection started: scopes the undo of a write that raced a purge.
        "consented_at": row.get("consented_at"),
    }


def permission_for(summary_type: str) -> str:
    """The Garmin permission a summary type needs: activities, their details and files
    need ACTIVITY_EXPORT; everything else (dailies, sleep, HRV, body composition, ...)
    HEALTH_EXPORT."""
    if summary_type in (*ACTIVITY_TYPES, DETAIL_TYPE, FILE_TYPE):
        return garmin_official.PERMISSION_ACTIVITY
    return garmin_official.PERMISSION_HEALTH


def _granted(user: dict[str, Any], permission: str) -> bool:
    """What the connection granted when the notification was resolved (NULL = unknown =
    allowed). A quick pre-check only: writes re-check live with ``_may_write``."""
    granted = user.get("granted_permissions")
    return granted is None or permission in granted


async def _may_write(db: Any, athlete_id: str, connection_id: Any, permission: str) -> bool:
    """Right before a write: the connection this work was read against still exists, isn't
    being torn down, and still grants ``permission``. Otherwise the data may already have
    been purged (or must be), so it isn't written."""
    ok = await asyncio.to_thread(garmin_official.still_connected, db, athlete_id, connection_id, permission)
    if not ok:
        logger.info(
            "[garmin.ingest] connection gone or %s withdrawn; not written athlete_id=%s", permission, athlete_id
        )
    return bool(ok)


def _new_write_scope(ctx: dict[str, Any] | None) -> dict[str, set[str]]:
    """Start recording what one save writes (workout ids, ISO days) for _confirm_write."""
    scope: dict[str, set[str]] = {"workouts": set(), "days": set()}
    if ctx is not None:
        ctx["_written"] = scope
    return scope


def _note_days(ctx: dict[str, Any] | None, *days: Any) -> None:
    scope = (ctx or {}).get("_written")
    if scope is not None:
        scope["days"].update(str(d.isoformat() if isinstance(d, date) else d)[:10] for d in days if d)


async def _confirm_write(
    db: Any, athlete_id: str, ctx: dict[str, Any] | None, permission: str, written: dict[str, set[str]]
) -> bool:
    """Right after a write: is its connection still there (same generation, not being torn
    down) and still sharing ``permission``? A purge that started between the check before
    the write and the write itself has already run past this data, so when the answer is
    no, the write undoes itself: the same purge, scoped to the workouts / days it just
    wrote. Returns True when the write stands.

    Not undone (left to the purge's delayed second pass, garmin_official.run_purge_followup):
    a failed read (unknown is not "gone"), and a write whose athlete has meanwhile
    reconnected with a newer connection that shares this kind: that connection covers the
    data, and its own rows for the same days can't be told apart. Never raises."""
    ctx = ctx or {}
    connection_id = ctx.get("connection_id", garmin_official.ANY_CONNECTION)
    try:
        state = await asyncio.to_thread(garmin_official.connection_state, db, athlete_id, connection_id, permission)
        if state is not False:
            if state is None:
                logger.warning("[garmin.ingest] post-write connection check failed; left to the purge follow-up athlete_id=%s", athlete_id)
            return True
        workouts = sorted(written.get("workouts") or ())
        days = sorted(written.get("days") or ())
        if not workouts and not days:
            return False
        current = await asyncio.to_thread(
            garmin_official.connection_state, db, athlete_id, garmin_official.ANY_CONNECTION, permission
        )
        if current is not False:
            logger.info(
                "[garmin.ingest] connection replaced during a write; %s athlete_id=%s",
                "kept under the new connection" if current else "left to the purge follow-up", athlete_id,
            )
            return True
        activities = permission == garmin_official.PERMISSION_ACTIVITY
        purged = await asyncio.to_thread(
            lambda: garmin_official.purge_garmin_data(
                db, athlete_id, activities=activities, health=not activities,
                since=ctx.get("consented_at"), workout_ids=workouts, dates=days,
            )
        )
        logger.info(
            "[garmin.ingest] connection gone or %s withdrawn during a write; undone athlete_id=%s purged=%s",
            permission, athlete_id, purged,
        )
        for key in ("debrief_now", "debrief_later"):
            if isinstance(ctx.get(key), set):
                ctx[key].difference_update(workouts)
        await garmin_official._after_purge(db, athlete_id)
    except Exception as exc:  # noqa: BLE001 - the purge's delayed second pass catches it
        logger.error(
            "[garmin.ingest] undoing a write that raced a purge failed athlete_id=%s error=%s",
            athlete_id, type(exc).__name__,
        )
    return False


def _mark_push(db: Any, athlete_id: str, connection_id: Any = garmin_official.ANY_CONNECTION) -> None:
    try:
        garmin_official.mark_push_received(db, athlete_id, connection_id=connection_id)
    except Exception:  # noqa: BLE001 - bookkeeping only
        logger.warning("[garmin.ingest] last_push_at stamp failed athlete_id=%s", athlete_id, exc_info=True)


def _record_device(
    db: Any, garmin_user_id: Any, device_name: str | None, connection_id: Any = garmin_official.ANY_CONNECTION
) -> None:
    if not garmin_user_id or not device_name:
        return
    try:
        garmin_official.record_device_model(db, str(garmin_user_id), device_name, connection_id=connection_id)
    except Exception:  # noqa: BLE001 - attribution only
        logger.warning("[garmin.ingest] device model update failed", exc_info=True)


def _mark_via_api(db: Any, table: str, athlete_id: str, **match: Any) -> None:
    """Mark Garmin rows this ingest wrote as received through the official API. Only
    source='garmin' rows. (Not biometrics: process_and_save_biometrics(via_garmin_api=True)
    sets that marker in the same write as the values, so the purge never misses a value.)"""
    try:
        q = db.table(table).update({API_MARKER: True}).eq("athlete_id", athlete_id).eq("source", PROVIDER)
        for key, value in match.items():
            q = q.in_(key, list(value)) if isinstance(value, (list, tuple, set)) else q.eq(key, value)
        q.execute()
    except Exception:  # noqa: BLE001 - the marker is bookkeeping; the data is stored
        logger.warning("[garmin.ingest] %s marker update failed athlete_id=%s", table, athlete_id, exc_info=True)


# --------------------------------------------------------------------------
# Ping callbacks
# --------------------------------------------------------------------------

def _allowed_callback_hosts() -> set[str]:
    raw = settings.GARMIN_CALLBACK_HOSTS or ""
    return {h.strip().lower() for h in raw.split(",") if h.strip()}


def validate_callback_url(url: Any) -> str:
    """The URL if it is https on an allowed Garmin host; else GarminCallbackRejected.

    The URL comes from the (path-token authenticated) notification body, but we still never send the
    user's bearer token anywhere but Garmin's API host.
    """
    if not isinstance(url, str) or not url:
        raise GarminCallbackRejected("missing callbackURL")
    parsed = urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() not in _allowed_callback_hosts():
        raise GarminCallbackRejected("callbackURL host not allowed")
    if parsed.username or parsed.password or (parsed.port not in (None, 443)):
        raise GarminCallbackRejected("callbackURL host not allowed")
    return url


def _transient(exc: Exception) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code == 429 or exc.response.status_code >= 500
    return isinstance(exc, httpx.TransportError)


async def _fetch_callback(url: str, access_token: str | None, max_bytes: int) -> bytes:
    """GET a ping callback with the user's bearer token, capped at ``max_bytes``; retries
    timeouts, 429 and 5xx (CALLBACK_RETRY_DELAYS_S)."""
    validate_callback_url(url)
    for delay in (*CALLBACK_RETRY_DELAYS_S, None):
        try:
            return await _fetch_callback_once(url, access_token, max_bytes)
        except Exception as exc:
            if delay is None or not _transient(exc):
                raise
            await asyncio.sleep(delay)
    raise AssertionError("unreachable")


async def _fetch_callback_once(url: str, access_token: str | None, max_bytes: int) -> bytes:
    headers = {"Accept": "application/json, application/octet-stream"}
    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"
    async with httpx.AsyncClient(timeout=CALLBACK_TIMEOUT_S, follow_redirects=False) as client:
        async with client.stream("GET", url, headers=headers) as resp:
            if resp.status_code != 200:
                raise httpx.HTTPStatusError(
                    f"garmin callback returned {resp.status_code}", request=resp.request, response=resp
                )
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError("garmin callback response too large")
                chunks.append(chunk)
    return b"".join(chunks)


async def _fetch_callback_summaries(url: str, access_token: str | None) -> list[dict[str, Any]]:
    import json

    body = await _fetch_callback(url, access_token, MAX_CALLBACK_JSON_BYTES)
    data = json.loads(body or b"[]")
    if isinstance(data, dict):
        # Some endpoints wrap the list in an object keyed by the summary type.
        lists = [v for v in data.values() if isinstance(v, list)]
        data = lists[0] if len(lists) == 1 else [data]
    return [d for d in data if isinstance(d, dict)] if isinstance(data, list) else []


# --------------------------------------------------------------------------
# Mapping: activities
# --------------------------------------------------------------------------

def _num(v: Any) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):  # expected: non-numeric provider value
        return None


def _epoch(v: Any) -> datetime | None:
    n = _num(v)
    if n is None:
        return None
    try:
        return datetime.fromtimestamp(n, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):  # expected: bad epoch
        return None


def _day(v: Any) -> date | None:
    try:
        return date.fromisoformat(str(v)[:10]) if v else None
    except ValueError:  # expected: bad calendarDate
        return None


def activity_id_of(summary: dict[str, Any]) -> Any:
    """Garmin's activity id: ``activityId``, else the numeric part of ``summaryId``."""
    aid = summary.get("activityId")
    if aid is None:
        sid = str(summary.get("summaryId") or "")
        aid = sid.split("-")[0] or None
    return aid


def device_name_of(summary: dict[str, Any]) -> str | None:
    """The recording device's model name (``deviceName``), trimmed, for "Garmin [device]".
    None for a manual activity (Garmin names its device "unknown")."""
    name = summary.get("deviceName")
    if not isinstance(name, str):
        return None
    name = name.strip()[:100]
    if not name or name.lower() == "unknown":
        return None
    return name


def is_manual_activity(summary: dict[str, Any]) -> bool:
    """Entered by hand (in Garmin Connect, or an upload): no device details or file follow."""
    return summary.get("manual") is True or device_name_of(summary) is None


def _type_key(summary: dict[str, Any]) -> str:
    key = summary.get("activityType")
    if isinstance(key, dict):
        key = key.get("typeKey")
    return str(key or "")


def is_transition(summary: dict[str, Any]) -> bool:
    """A multisport transition leg (TRANSITION, BIKE_TO_RUN_TRANSITION_V2, ...): not a workout."""
    return "TRANSITION" in _type_key(summary).upper()


def is_multisport_parent(summary: dict[str, Any]) -> bool:
    return bool(summary.get("isParent")) or _type_key(summary).upper() in ("MULTI_SPORT", "MULTISPORT")


def build_activity_payload(summary: dict[str, Any]) -> WorkoutPayload | None:
    """An Activity API activity summary as a WorkoutPayload (None if unusable)."""
    activity_id = activity_id_of(summary)
    started = _epoch(summary.get("startTimeInSeconds"))
    if activity_id is None or started is None:
        return None
    if summary.get("isParent") or is_transition(summary):
        # A multisport parent: its legs arrive as their own activities (parentSummaryId).
        # A transition leg isn't a workout (the poll skips them too).
        return None
    duration = garmin_svc._round_int(summary.get("durationInSeconds"))
    try:
        garmin_id = int(activity_id)
    except (TypeError, ValueError):  # expected: non-numeric id
        garmin_id = None
    return WorkoutPayload(
        source=PROVIDER,
        external_id=str(activity_id),
        garmin_activity_id=garmin_id,
        sport=garmin_svc.map_garmin_connect_sport(_type_key(summary)),
        started_at=started,
        ended_at=started + timedelta(seconds=duration) if duration else None,
        duration_seconds=duration,
        distance_m=_num(summary.get("distanceInMeters")),
        elevation_gain_m=_num(summary.get("totalElevationGainInMeters")),
        calories=_num(summary.get("activeKilocalories")),
        avg_hr=garmin_svc._round_int(summary.get("averageHeartRateInBeatsPerMinute")),
        max_hr=garmin_svc._round_int(summary.get("maxHeartRateInBeatsPerMinute")),
        avg_pace_sec_km=garmin_svc._avg_pace_sec_km_from_speed(summary.get("averageSpeedInMetersPerSecond")),
        title=summary.get("activityName") or None,
    )


def _set_duration(payload: WorkoutPayload, seconds: int | None) -> None:
    """Use ``seconds`` as the workout's duration when it is longer (elapsed time, pauses
    included, like the poll, Strava and WHOOP: what cross-source dedupe compares)."""
    if not seconds or seconds > MAX_DURATION_SECONDS:
        return
    if payload.duration_seconds and seconds <= payload.duration_seconds:
        return
    payload.duration_seconds = int(seconds)
    payload.ended_at = payload.start_time + timedelta(seconds=int(seconds))


def _sorted_samples(samples: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    return sorted(
        (s for s in (samples or []) if isinstance(s, dict) and _num(s.get("startTimeInSeconds")) is not None),
        key=lambda s: _num(s.get("startTimeInSeconds")),
    )


def streams_from_samples(samples: list[dict[str, Any]] | None) -> dict[str, list]:
    """Activity-details ``samples`` as Strava-shaped streams (the shape garmin.py's FIT path
    produces), so charts, zones and TSS treat them the same way."""
    rows = _sorted_samples(samples)
    if not rows:
        return {}
    t0 = _num(rows[0]["startTimeInSeconds"])
    series: dict[str, list] = {
        "time": [int(_num(s["startTimeInSeconds"]) - t0) for s in rows],
        "heartrate": [],
        "watts": [],
        "cadence": [],
        "velocity_smooth": [],
        "altitude": [],
        "distance": [],
    }
    latlng: list[list[float]] = []
    for s in rows:
        series["heartrate"].append(garmin_svc._round_int(s.get("heartRate", s.get("heartrate"))))
        series["watts"].append(garmin_svc._round_int(s.get("powerInWatts")))
        cad = _num(s.get("bikeCadenceInRPM"))
        if cad is None:
            steps = _num(s.get("stepsPerMinute"))
            # FIT/Strava run cadence counts one foot (strides per minute).
            cad = steps / 2.0 if steps is not None else _num(s.get("swimCadenceInStrokesPerMinute"))
        series["cadence"].append(garmin_svc._round_int(cad))
        series["velocity_smooth"].append(_num(s.get("speedMetersPerSecond")))
        series["altitude"].append(_num(s.get("elevationInMeters")))
        series["distance"].append(_num(s.get("totalDistanceInMeters")))
        lat, lng = _num(s.get("latitudeInDegree")), _num(s.get("longitudeInDegree"))
        if lat is not None and lng is not None:
            latlng.append([lat, lng])
    out = {"time": series.pop("time")}
    for key, values in series.items():
        if any(v is not None for v in values):
            out[key] = values
    if latlng:
        out["latlng"] = latlng
    return out


def power_from_samples(samples: list[dict[str, Any]] | None) -> tuple[int, int] | None:
    """``(average, normalized)`` power from activity-details samples, or None without power.

    Activity summaries carry no power, so it comes from the samples: each value is held
    until the next sample (1 Hz), a gap longer than POWER_FILL_MAX_S (a pause) counting 1 s,
    then the usual 30 s rolling normalized power (algorithms.normalized_power).
    """
    import numpy as np

    from app.services.algorithms import normalized_power

    rows = _sorted_samples(samples)
    values: list[float] = []
    for cur, nxt in zip(rows, [*rows[1:], None]):
        p = _num(cur.get("powerInWatts"))
        if p is None or p < 0:
            continue
        span = 1
        if nxt is not None:
            gap = int(_num(nxt["startTimeInSeconds"]) - _num(cur["startTimeInSeconds"]))
            span = gap if 0 < gap <= POWER_FILL_MAX_S else (0 if gap <= 0 else 1)
        values.extend([p] * span)
    if not values:
        return None
    arr = np.asarray(values, dtype=float)
    avg = int(round(float(arr.mean())))
    norm = int(round(normalized_power(arr)))
    return avg, norm


def elapsed_from_samples(samples: list[dict[str, Any]] | None) -> int | None:
    """Elapsed (clock) time of the activity: the samples' largest ``clockDurationInSeconds``."""
    best = None
    for s in samples or []:
        if isinstance(s, dict):
            v = _num(s.get("clockDurationInSeconds"))
            if v is not None and v > 0 and (best is None or v > best):
                best = v
    return int(round(best)) if best else None


def _avg(values: list[Any]) -> float | None:
    nums = [float(v) for v in values if v is not None]
    return sum(nums) / len(nums) if nums else None


def laps_from_details(detail: dict[str, Any], streams: dict[str, list]) -> list[dict[str, Any]]:
    """Activity-details ``laps`` (start times only) as activity_laps rows over the sample
    streams, for an activity without a FIT file (the FIT file's laps replace them)."""
    rows = _sorted_samples(detail.get("samples"))
    starts = sorted({
        int(t) for lap in (detail.get("laps") or [])
        if isinstance(lap, dict) and (t := _num(lap.get("startTimeInSeconds"))) is not None
    })
    if not rows or not starts or not streams.get("time"):
        return []
    times = [_num(s["startTimeInSeconds"]) for s in rows]
    t_end = times[-1] + 1
    laps: list[dict[str, Any]] = []
    for i, start in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else t_end
        lo = bisect.bisect_left(times, start)
        hi = bisect.bisect_left(times, end) - 1
        if hi < lo:
            continue

        def seg(key: str) -> list[Any]:
            return (streams.get(key) or [])[lo:hi + 1]

        elapsed = max(1, int(end - max(start, times[0])))
        dist = [d for d in seg("distance") if d is not None]
        distance = round(dist[-1] - dist[0], 1) if len(dist) >= 2 else None
        alt = [a for a in seg("altitude") if a is not None]
        gain = sum(b - a for a, b in zip(alt, alt[1:]) if b > a) if len(alt) >= 2 else None
        hr = [h for h in seg("heartrate") if h]
        watts, cad = _avg(seg("watts")), _avg(seg("cadence"))
        laps.append({
            "lap_index": len(laps),
            "start_index": lo,
            "end_index": hi,
            "elapsed_time": elapsed,
            "moving_time": None,
            "distance": distance,
            "average_heartrate": round(sum(hr) / len(hr), 1) if hr else None,
            "max_heartrate": max(hr) if hr else None,
            "average_watts": round(watts, 1) if watts is not None else None,
            "average_cadence": round(cad, 1) if cad is not None else None,
            "average_speed": round(distance / elapsed, 3) if distance else None,
            "total_elevation_gain": round(gain, 1) if gain is not None else None,
        })
    return laps


def parse_tcx(data: bytes) -> dict[str, Any] | None:
    """A TCX activity file in ``garmin._parse_fit``'s output shape (records, laps; no
    sessions), so fit_streams_and_laps slices it the same way. DTDs and entities are
    refused (defusedxml). None if unreadable."""
    import io

    import defusedxml.ElementTree as DET

    from app.services.history_import import _local, _parse_time

    out: dict[str, Any] = {
        "timestamps": [], "heartrate": [], "watts": [], "cadence": [], "velocity_smooth": [],
        "altitude": [], "distance": [], "latlng": [], "laps": [], "sessions": [], "file_type": "activity",
    }
    lap_start = 0

    def child_num(el: Any, name: str) -> float | None:
        for c in el:
            if _local(c.tag) == name:
                return _num(c.text)
        return None

    try:
        for event, el in DET.iterparse(io.BytesIO(data), events=("start", "end"), forbid_dtd=True):
            tag = _local(el.tag)
            if event == "start":
                if tag == "Lap":
                    lap_start = len(out["timestamps"])
                continue
            if tag == "Trackpoint":
                vals: dict[str, Any] = {}
                for c in el.iter():
                    ctag = _local(c.tag)
                    if ctag in ("Time", "DistanceMeters", "AltitudeMeters", "Cadence", "Watts", "Speed",
                                "LatitudeDegrees", "LongitudeDegrees", "RunCadence"):
                        vals[ctag] = c.text
                    elif ctag == "Value" and "hr" not in vals:
                        vals["hr"] = c.text
                ts = _parse_time(vals.get("Time"))
                el.clear()
                if ts is None:
                    continue
                idx = len(out["timestamps"])
                out["timestamps"].append(ts)
                out["heartrate"].append(garmin_svc._round_int(vals.get("hr")))
                out["watts"].append(garmin_svc._round_int(vals.get("Watts")))
                out["cadence"].append(garmin_svc._round_int(vals.get("Cadence") or vals.get("RunCadence")))
                out["velocity_smooth"].append(_num(vals.get("Speed")))
                out["altitude"].append(_num(vals.get("AltitudeMeters")))
                out["distance"].append(_num(vals.get("DistanceMeters")))
                lat, lng = _num(vals.get("LatitudeDegrees")), _num(vals.get("LongitudeDegrees"))
                if lat is not None and lng is not None:
                    out["latlng"].append((idx, [lat, lng]))
            elif tag == "Lap":
                end = len(out["timestamps"]) - 1
                elapsed = child_num(el, "TotalTimeSeconds")
                dist = child_num(el, "DistanceMeters")
                hr_avg = hr_max = None
                for c in el:
                    if _local(c.tag) == "AverageHeartRateBpm":
                        hr_avg = child_num(c, "Value")
                    elif _local(c.tag) == "MaximumHeartRateBpm":
                        hr_max = child_num(c, "Value")
                ok = end >= lap_start
                out["laps"].append({
                    "lap_index": len(out["laps"]),
                    "start_index": lap_start if ok else None,
                    "end_index": end if ok else None,
                    "elapsed_time": garmin_svc._round_int(elapsed),
                    "moving_time": garmin_svc._round_int(elapsed),
                    "distance": dist,
                    "average_heartrate": hr_avg,
                    "max_heartrate": hr_max,
                    "average_watts": None,
                    "average_cadence": child_num(el, "Cadence"),
                    "average_speed": (dist / elapsed) if dist and elapsed else None,
                    "total_elevation_gain": None,
                })
                el.clear()
    except Exception as exc:  # noqa: BLE001 - malformed / forbidden XML
        logger.info("[garmin.ingest] unreadable TCX file error=%s", type(exc).__name__)
        return None
    return out if out["timestamps"] else None


# --------------------------------------------------------------------------
# Mapping: health summaries (shaped into garminconnect responses so the poll's
# mapping helpers in garmin.py are reused unchanged)
# --------------------------------------------------------------------------

_SLEEP_STAGE_KEYS = {"deep": "deep", "light": "light", "rem": "rem", "awake": "awake"}


def sleep_stage_segments(summary: dict[str, Any]) -> list[dict[str, Any]]:
    """``sleepLevelsMap`` as [{stage, start_at, end_at}] (UTC, sorted)."""
    levels = summary.get("sleepLevelsMap")
    if not isinstance(levels, dict):
        return []
    segments: list[dict[str, Any]] = []
    for key, stage in _SLEEP_STAGE_KEYS.items():
        for seg in levels.get(key) or []:
            if not isinstance(seg, dict):
                continue
            start, end = _epoch(seg.get("startTimeInSeconds")), _epoch(seg.get("endTimeInSeconds"))
            if start is None or end is None or end <= start:
                continue
            segments.append({"stage": stage, "start_at": start, "end_at": end})
    segments.sort(key=lambda s: s["start_at"])
    return segments


def _mean(values: Any) -> float | None:
    nums = [n for n in (_num(v) for v in (values or {}).values()) if n is not None and n > 0] if isinstance(values, dict) else []
    return round(sum(nums) / len(nums), 1) if nums else None


_STAGE_FIELDS = (
    ("deepSleepSeconds", "deepSleepDurationInSeconds"),
    ("lightSleepSeconds", "lightSleepDurationInSeconds"),
    ("remSleepSeconds", "remSleepInSeconds"),
    ("awakeSleepSeconds", "awakeDurationInSeconds"),
)


def sleep_stages_measured(summary: dict[str, Any]) -> bool:
    """False for an off-wrist night (``validation`` OFF_WRIST, or every stage 0 / missing):
    only its start and end are known, and its stage times are not measurements."""
    if str(summary.get("validation") or "").upper() == "OFF_WRIST":
        return False
    return any((_num(summary.get(src)) or 0) > 0 for _dto, src in _STAGE_FIELDS)


def shape_sleep(summary: dict[str, Any]) -> dict[str, Any]:
    """A Health API sleep summary in garminconnect ``get_sleep_data`` shape. Stage times
    are None on an off-wrist night (not 0 %: nothing was measured)."""
    start = _num(summary.get("startTimeInSeconds"))
    measured = sleep_stages_measured(summary)
    stages = {
        dto: (_num(summary.get(src)) if measured and summary.get(src) is not None else None)
        for dto, src in _STAGE_FIELDS
    }
    deep, light, rem, awake = (stages[dto] or 0 for dto, _src in _STAGE_FIELDS)
    asleep = (deep + light + rem) or (_num(summary.get("durationInSeconds")) or 0)
    segments = sleep_stage_segments(summary)
    end = None
    if segments:
        end = max(s["end_at"] for s in segments).timestamp()
    elif start is not None:
        unmeasurable = _num(summary.get("unmeasurableSleepInSeconds"))
        if unmeasurable is None:
            unmeasurable = _num(summary.get("unmeasurableSleepDurationInSeconds"))
        end = start + asleep + awake + (unmeasurable or 0)
    dto = {
        "sleepTimeSeconds": asleep or None,
        **stages,
        "sleepStartTimestampGMT": start * 1000 if start is not None else None,
        "sleepEndTimestampGMT": end * 1000 if end is not None else None,
        "averageSpO2Value": _mean(summary.get("timeOffsetSleepSpo2")),
    }
    return {"dailySleepDTO": dto}


def naps_from_sleep(summary: dict[str, Any]) -> list[dict[str, Any]]:
    """Naps on a sleep summary (``naps``) in parse_garmin_naps' output shape."""
    out: list[dict[str, Any]] = []
    for n in summary.get("naps") or []:
        if not isinstance(n, dict):
            continue
        start = _epoch(n.get("napStartTimeInSeconds") or n.get("startTimeInSeconds"))
        dur = _num(n.get("napDurationInSeconds") or n.get("durationInSeconds"))
        if start is None or not dur or dur < 60:
            continue
        out.append({
            "start": start,
            "end": start + timedelta(seconds=dur),
            "duration_min": int(round(dur / 60.0)),
            "calendar_date": n.get("calendarDate") or summary.get("calendarDate"),
        })
    return out


def heart_rates_from_daily(summary: dict[str, Any]) -> dict[str, Any]:
    """A daily summary in garminconnect ``get_heart_rates`` shape: 2-minute average
    ``heartRateValues`` ([epoch ms, bpm]) plus ``restingHeartRate``."""
    start = _num(summary.get("startTimeInSeconds"))
    buckets: dict[int, list[float]] = defaultdict(list)
    samples = summary.get("timeOffsetHeartRateSamples")
    if start is not None and isinstance(samples, dict):
        for off, bpm in samples.items():
            o, b = _num(off), _num(bpm)
            if o is None or b is None or b <= 0:
                continue
            ts = int(start + o)
            buckets[ts - ts % HR_BUCKET_SEC].append(b)
    values = [[ts * 1000, int(round(sum(v) / len(v)))] for ts, v in sorted(buckets.items())]
    return {
        "heartRateValues": values,
        "restingHeartRate": summary.get("restingHeartRateInBeatsPerMinute"),
    }


def _spo2_samples(summary: dict[str, Any]) -> list[tuple[float, float]]:
    """``timeOffsetSpo2Values`` as sorted (epoch s, SpO2 %). A 0 (or negative /
    non-numeric) reading is not physiological and is dropped, as the poll does."""
    start = _num(summary.get("startTimeInSeconds"))
    values = summary.get("timeOffsetSpo2Values")
    if start is None or not isinstance(values, dict):
        return []
    out: list[tuple[float, float]] = []
    for off, v in values.items():
        o, pct = _num(off), _num(v)
        if o is None or pct is None or pct <= 0:
            continue
        out.append((start + o, pct))
    out.sort()
    return out


def sleep_spo2_from_pulse_ox(
    samples: list[tuple[float, float]], bedtime: datetime, wakeup: datetime
) -> float | None:
    """Mean SpO2 of the samples in [bedtime, wakeup] (the poll's ``averageSpO2Value`` is
    the sleep average), or None when they don't cover the night (see MIN_SLEEP_SPO2_*)."""
    lo, hi = bedtime.timestamp(), wakeup.timestamp()
    vals = [pct for ts, pct in samples if lo <= ts <= hi]
    needed = max(MIN_SLEEP_SPO2_SAMPLES, MIN_SLEEP_SPO2_COVERAGE * (hi - lo) / 60.0)
    if len(vals) < needed:
        return None
    return round(sum(vals) / len(vals), 1)


def skin_temp_sleep_shape(summary: dict[str, Any]) -> dict[str, Any] | None:
    """A Health API skinTemp summary in the ``get_sleep_data`` top-level shape the poll
    reads (``avgSkinTempDeviationC`` gated on ``skinTempDataExists``), or None without a
    numeric ``avgDeviationCelsius``. Garmin only sends the summary once the baseline is
    established, so 0.0 is a real "no change" reading here."""
    dev = _num(summary.get("avgDeviationCelsius"))
    if dev is None:
        return None
    return {"skinTempDataExists": True, "avgSkinTempDeviationC": dev}


def weigh_in_from_body_comp(summary: dict[str, Any], offset_sec: Any = None) -> dict[str, Any] | None:
    """A body composition summary as a ``weigh_ins`` row (no athlete id)."""
    from app.services.weight import valid_weight

    measured = _epoch(summary.get("measurementTimeInSeconds"))
    grams = _num(summary.get("weightInGrams"))
    kg = valid_weight(grams / 1000.0) if grams else None
    if measured is None or kg is None:
        return None
    offset = _num(summary.get("measurementTimeOffsetInSeconds"))
    if offset is None:
        offset = _num(offset_sec) or 0
    fat = _num(summary.get("bodyFatInPercent"))
    ext = summary.get("summaryId") or f"m{int(measured.timestamp())}"
    return {
        "date": (measured + timedelta(seconds=offset)).date().isoformat(),
        "measured_at": measured.isoformat(),
        "weight_kg": kg,
        "body_fat_pct": round(fat, 1) if fat is not None and 2 <= fat <= 75 else None,
        "source": PROVIDER,
        "external_id": f"official:{ext}",
        "time_known": True,
        API_MARKER: True,
    }


# --------------------------------------------------------------------------
# Savers (one summary each). Return True when something was written.
# --------------------------------------------------------------------------

def _mark_workout(db: Any, workout_id: str, device_name: str | None) -> None:
    """Mark the workout as carrying data received through the official API, and give it
    its device name. The marker goes on any row, including a Strava/WHOOP-sourced row the
    Garmin activity was merged into: on disconnect provider_purge then strips only Garmin's
    contribution (ids, metrics) from such a row. The device name only labels a row whose
    own source is Garmin ("Garmin [device]" must not appear on a Strava workout)."""
    try:
        db.table("workouts").update({API_MARKER: True}).eq("id", workout_id).execute()
        if device_name:
            db.table("workouts").update({"device_name": device_name}).eq("id", workout_id).eq("source", PROVIDER).execute()
    except Exception:
        logger.warning("[garmin.ingest] workout marker update failed workout_id=%s", workout_id, exc_info=True)


def _note_workout(
    ctx: dict[str, Any] | None, workout_id: str, started: datetime, debrief: str | None = None
) -> None:
    """Remember a saved workout for the end-of-notification strain refresh and debrief.

    ``debrief``: "now" once the workout is complete (details or file stored, or a manual
    activity, which gets neither), "later" for a device activity's bare summary (its
    details usually follow within seconds; DEBRIEF_FALLBACK_DELAY_S otherwise).
    """
    if ctx is None:
        return
    if ctx.get("_written") is not None:
        ctx["_written"]["workouts"].add(workout_id)
    ctx.setdefault("workouts", {})[workout_id] = started
    if debrief == "now":
        ctx.setdefault("debrief_now", set()).add(workout_id)
    elif debrief == "later":
        ctx.setdefault("debrief_later", set()).add(workout_id)


_STORED_WORKOUT_COLUMNS = "id,started_at,duration_seconds,sport,avg_power_w,norm_power_w,rpe,rpe_source"


def _stored_workout(db: Any, athlete_id: str, activity_id: Any) -> dict[str, Any] | None:
    """The stored workout of a Garmin activity id (any source: it may be merged), or None."""
    try:
        garmin_id = int(activity_id)
    except (TypeError, ValueError):  # expected: non-numeric id
        return None
    res = (
        db.table("workouts").select(_STORED_WORKOUT_COLUMNS).eq("athlete_id", athlete_id)
        .eq("garmin_activity_id", garmin_id).limit(1).execute()
    )
    rows = getattr(res, "data", None)
    if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
        return None
    return rows[0]


def _keep_stored_duration(db: Any, athlete_id: str, payload: WorkoutPayload) -> None:
    """A re-sent summary carries timer time; keep the longer elapsed time already stored
    from the details / file (cross-source dedupe compares elapsed time)."""
    if payload.garmin_activity_id is None:
        return
    try:
        row = _stored_workout(db, athlete_id, payload.garmin_activity_id)
    except Exception:  # noqa: BLE001 - the summary's own duration then stands
        logger.warning("[garmin.ingest] stored workout read failed", exc_info=True)
        return
    if row:
        _set_duration(payload, garmin_svc._round_int(row.get("duration_seconds")))


async def save_activity(
    db: Any, athlete_id: str, summary: dict[str, Any], ctx: dict[str, Any] | None = None,
    *, user_edit: bool = False,
) -> str | None:
    """Store an activity summary; returns the workout id (None if skipped). ``user_edit``
    (manuallyUpdatedActivities): the user changed the activity in Garmin Connect, e.g.
    trimmed it, so its duration replaces the stored one even when shorter."""
    payload = build_activity_payload(summary)
    if payload is None:
        return None
    if not user_edit:
        await asyncio.to_thread(_keep_stored_duration, db, athlete_id, payload)
    workout_id = await process_and_save_workout(
        payload, athlete_id, db, skip_tss_recalc=True, skip_daily_strain_refresh=True
    )
    if not workout_id:
        return None
    device = device_name_of(summary)
    await asyncio.to_thread(_mark_workout, db, str(workout_id), device)
    await asyncio.to_thread(
        _record_device, db, summary.get("userId") or (ctx or {}).get("garmin_user_id"), device,
        (ctx or {}).get("connection_id", garmin_official.ANY_CONNECTION),
    )
    _note_workout(ctx, str(workout_id), payload.start_time, "now" if is_manual_activity(summary) else "later")
    return str(workout_id)


def _streams_changed(ctx: dict[str, Any] | None, workout_id: str) -> None:
    if ctx is not None:
        ctx.setdefault("streams_changed", set()).add(workout_id)


async def save_activity_details(
    db: Any, athlete_id: str, detail: dict[str, Any], ctx: dict[str, Any] | None = None
) -> bool:
    """Store an activity-details summary: the workout (from its ``summary``, with power and
    elapsed time from the samples) plus streams, zones and laps."""
    summary = dict(detail.get("summary") or {})
    summary.setdefault("activityId", detail.get("activityId"))
    summary.setdefault("summaryId", detail.get("summaryId"))
    summary.setdefault("userId", detail.get("userId"))
    payload = build_activity_payload(summary)
    if payload is None:
        return False
    samples = detail.get("samples")
    power = power_from_samples(samples)
    if power is not None:
        # Scored with power TSS when the athlete has an FTP (it replaces a heart-rate TSS).
        payload.average_power, payload.normalized_power = power
    _set_duration(payload, elapsed_from_samples(samples))
    await asyncio.to_thread(_keep_stored_duration, db, athlete_id, payload)
    workout_id = await process_and_save_workout(
        payload, athlete_id, db, skip_tss_recalc=True, skip_daily_strain_refresh=True
    )
    if not workout_id:
        return False
    workout_id = str(workout_id)
    device = device_name_of(summary)
    await asyncio.to_thread(_mark_workout, db, workout_id, device)
    await asyncio.to_thread(
        _record_device, db, summary.get("userId") or (ctx or {}).get("garmin_user_id"), device,
        (ctx or {}).get("connection_id", garmin_official.ANY_CONNECTION),
    )
    _note_workout(ctx, workout_id, payload.start_time, "now")
    streams = streams_from_samples(samples)
    if not streams:
        return True
    # Garmin doesn't order notifications: when streams are already stored (the FIT file,
    # or an earlier details push), keep them. The FIT file is the richer source, and a
    # re-sent details push would otherwise replace it with the coarser samples.
    if await asyncio.to_thread(garmin_svc._streams_already_stored, db, workout_id):
        return True
    saved = await asyncio.to_thread(garmin_svc._upsert_activity_streams, db, workout_id, athlete_id, streams)
    if saved:
        _streams_changed(ctx, workout_id)
        await asyncio.to_thread(
            garmin_svc._update_workout_hr_zones_from_streams,
            db, workout_id, athlete_id, streams, payload.duration_seconds, payload.workout_type,
        )
        laps = laps_from_details(detail, streams)
        if laps:
            await asyncio.to_thread(garmin_svc._persist_activity_laps, db, workout_id, athlete_id, laps)
    return True


def _parse_activity_file(file_type: str, raw: bytes, activity_id: Any) -> dict[str, Any] | None:
    """A downloaded activity file as ``garmin._parse_fit``'s shape, or ``{"streams": ...}``
    for a GPX track (no laps or sessions). None if unreadable."""
    if file_type == "FIT":
        fit_bytes = raw if raw[8:12] == b".FIT" else garmin_svc._extract_fit_bytes(raw)
        return garmin_svc._parse_fit(fit_bytes, activity_id) if fit_bytes else None
    if file_type == "TCX":
        return parse_tcx(raw)
    from app.services.history_import import parse_gpx_activities

    try:
        acts = parse_gpx_activities(raw)
    except ValueError:  # expected: unreadable GPX
        return None
    return {"streams": acts[0].streams} if acts and acts[0].streams else None


def _utc(dt: Any) -> datetime | None:
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        except ValueError:  # expected: unparseable timestamp
            return None
    if not isinstance(dt, datetime):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _leg_sessions(parsed: dict[str, Any]) -> list[dict[str, Any]]:
    return [s for s in parsed.get("sessions") or [] if "transition" not in str(s.get("sport") or "").lower()]


def _file_session(parsed: dict[str, Any], started: datetime | None) -> dict[str, Any] | None:
    """The FIT session describing this workout: the only one, else the one starting nearest
    the workout (a multisport file has one per leg)."""
    sessions = _leg_sessions(parsed)
    if len(sessions) == 1:
        return sessions[0]
    best = None
    for s in sessions:
        s_start = _utc(s.get("start"))
        if s_start is None or started is None:
            continue
        gap = abs((s_start - started).total_seconds())
        if gap <= garmin_svc._LEG_SESSION_MATCH_S and (best is None or gap < best[0]):
            best = (gap, s)
    return best[1] if best else None


def file_streams_and_laps(
    parsed: dict[str, Any], workout: dict[str, Any]
) -> tuple[dict[str, list], list[dict[str, Any]], dict[str, Any] | None]:
    """Streams, laps and session summary for one stored workout from its parsed file. A
    multisport file (several leg sessions) gives each leg only its own slice, like the poll."""
    if "streams" in parsed:
        return parsed["streams"], [], None
    started = _utc(workout.get("started_at"))
    n = len(parsed["timestamps"])
    lo, hi = 0, n
    if len(_leg_sessions(parsed)) > 1 and started is not None:
        lo, hi = garmin_svc.multisport_leg_window(parsed, started, workout.get("duration_seconds"))
        if hi <= lo:
            return {}, [], None
    streams, laps = garmin_svc.fit_streams_and_laps(parsed, lo, hi)
    return streams, laps, _file_session(parsed, started)


def _session_rpe(session: dict[str, Any] | None) -> float | None:
    """The watch's post-activity RPE on the session (0-100, 10 per CR10 step) as 1-10."""
    raw = _num((session or {}).get("workout_rpe"))
    if raw is None:
        return None
    v = raw / 10.0
    return round(v, 1) if 1.0 <= v <= 10.0 else None


async def _rescore_from_file(
    db: Any, athlete_id: str, activity_id: Any, workout_id: str, session: dict[str, Any] | None,
) -> None:
    """Fill what only the file has (power, elapsed time, RPE) into the stored workout and
    re-score it: power TSS replaces a heart-rate TSS; the stored heart-rate zones stay."""
    if not session:
        return
    from app.services.processing import _RECOMPUTE_WORKOUT_COLUMNS, _workout_row_to_payload

    res = await asyncio.to_thread(
        lambda: db.table("workouts").select(_RECOMPUTE_WORKOUT_COLUMNS + ",rpe,rpe_source")
        .eq("id", workout_id).maybe_single().execute()
    )
    row = getattr(res, "data", None) if res else None
    if not isinstance(row, dict) or not row.get("started_at"):
        return
    avg_power = garmin_svc._round_int(session.get("avg_power"))
    norm_power = garmin_svc._round_int(session.get("norm_power"))
    elapsed = garmin_svc._round_int(session.get("elapsed"))
    rpe = _session_rpe(session)
    changed = (
        (norm_power and norm_power != row.get("norm_power_w"))
        or (avg_power and row.get("avg_power_w") is None)
        or (elapsed and elapsed > (row.get("duration_seconds") or 0))
        or (rpe is not None and row.get("rpe") is None)
    )
    if not changed:
        return
    payload = _workout_row_to_payload(row)
    payload.source = PROVIDER
    payload.external_id = str(activity_id)
    try:
        payload.garmin_activity_id = int(activity_id)
    except (TypeError, ValueError):  # expected: non-numeric id
        pass
    if avg_power:
        payload.average_power = avg_power
    if norm_power:
        payload.normalized_power = norm_power
    _set_duration(payload, elapsed)
    if rpe is not None:
        payload.rpe, payload.rpe_source = rpe, "vendor"
    await process_and_save_workout(payload, athlete_id, db, skip_tss_recalc=True, skip_daily_strain_refresh=True)


class _NoDownloadSlot(Exception):
    """The client-wide activity file budget had no slot in time."""


async def _download_activity_file(url: Any, access_token: str | None) -> bytes:
    """Download an activity file, retrying timeouts, 429 and 5xx like ``_fetch_callback``,
    but every request (retries included) takes its own slot of the client-wide budget.
    Raises _NoDownloadSlot when no slot frees up."""
    from app.services import garmin_official_jobs as jobs

    validate_callback_url(url)
    for delay in (*CALLBACK_RETRY_DELAYS_S, None):
        if not await jobs.acquire_file_download_slot():
            raise _NoDownloadSlot()
        try:
            return await _fetch_callback_once(url, access_token, MAX_CALLBACK_FIT_BYTES)
        except Exception as exc:
            if delay is None or not _transient(exc):
                raise
            await asyncio.sleep(delay)
    raise AssertionError("unreachable")


async def save_activity_file(
    db: Any, athlete_id: str, access_token: str | None, entry: dict[str, Any],
    ctx: dict[str, Any] | None = None, *, connection_id: Any = garmin_official.ANY_CONNECTION,
) -> str:
    """Download an activity file (ping) and store its streams, laps, power, elapsed time and
    RPE on the stored workout. Returns FILE_SAVED / FILE_DROPPED / FILE_WAIT / FILE_RETRY.

    The file is richer than ``activityDetails`` samples (laps, enhanced speed/altitude), so
    it replaces stored streams. The callback URL works once: nothing is downloaded until the
    workout is stored (FILE_WAIT: the caller keeps the entry and retries), and each download
    request takes a slot of the client-wide budget (garmin_official_jobs).

    ``connection_id``: the connection generation the file was received on. It is checked
    (with ACTIVITY_EXPORT) before the download and again right before the writes; a file
    whose connection is gone or no longer shares activities is dropped.
    """
    permission = garmin_official.PERMISSION_ACTIVITY

    file_type = str(entry.get("fileType") or "FIT").upper()
    if file_type not in ACTIVITY_FILE_TYPES:
        logger.info("[garmin.ingest] activity file type not stored type=%s summary_id=%s", file_type, entry.get("summaryId"))
        return FILE_DROPPED
    if is_transition(entry) or is_multisport_parent(entry):
        # Neither is stored as a workout; each leg's own file carries its slice.
        return FILE_DROPPED
    activity_id = activity_id_of(entry)
    workout = await asyncio.to_thread(_stored_workout, db, athlete_id, activity_id)
    if workout is None:
        logger.info("[garmin.ingest] activity file before its activity; kept summary_id=%s", entry.get("summaryId"))
        return FILE_WAIT
    workout_id = str(workout["id"])
    if not await _may_write(db, athlete_id, connection_id, permission):
        return FILE_DROPPED
    if not access_token:
        # No usable token right now (refresh failed or rejected): keep the file for a
        # retry rather than spend a download slot on a request Garmin would refuse.
        logger.info("[garmin.ingest] activity file kept: no access token summary_id=%s", entry.get("summaryId"))
        return FILE_RETRY
    try:
        raw = await _download_activity_file(entry.get("callbackURL"), access_token)
    except _NoDownloadSlot:
        return FILE_RETRY
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        if code == 410:
            logger.info("[garmin.ingest] activity file URL gone (410) summary_id=%s", entry.get("summaryId"))
            return FILE_DROPPED
        if code in (401, 403) or _transient(exc):
            return FILE_RETRY
        raise
    except httpx.TransportError:
        return FILE_RETRY
    parsed = await asyncio.to_thread(_parse_activity_file, file_type, raw, activity_id)
    if not parsed or not (parsed.get("timestamps") or parsed.get("streams")):
        return FILE_DROPPED
    streams, laps, session = file_streams_and_laps(parsed, workout)
    async with _athlete_lock(athlete_id):
        if not await _may_write(db, athlete_id, connection_id, permission):
            return FILE_DROPPED
        if await asyncio.to_thread(garmin_svc._upsert_activity_streams, db, workout_id, athlete_id, streams):
            _streams_changed(ctx, workout_id)
            duration = garmin_svc._round_int((session or {}).get("elapsed"))
            duration = max(duration or 0, garmin_svc._round_int(workout.get("duration_seconds")) or 0) or None
            await asyncio.to_thread(
                garmin_svc._update_workout_hr_zones_from_streams,
                db, workout_id, athlete_id, streams, duration, workout.get("sport"),
            )
        if laps:
            await asyncio.to_thread(garmin_svc._persist_activity_laps, db, workout_id, athlete_id, laps)
        await _rescore_from_file(db, athlete_id, activity_id, workout_id, session)
        await asyncio.to_thread(_mark_workout, db, workout_id, device_name_of(entry))
        file_ctx = {**(ctx or {}), "connection_id": connection_id}
        if not await _confirm_write(db, athlete_id, file_ctx, permission, {"workouts": {workout_id}}):
            return FILE_DROPPED
    started = _utc(workout.get("started_at")) or _epoch(entry.get("startTimeInSeconds")) or datetime.now(timezone.utc)
    # Day strain and the PMC follow the new zones / TSS; the debrief claims each workout
    # once, so a debrief already sent after the details isn't repeated.
    _note_workout(ctx, workout_id, started, "now")
    return FILE_SAVED


async def save_daily(db: Any, athlete_id: str, summary: dict[str, Any], ctx: dict[str, Any] | None = None) -> bool:
    day = _day(summary.get("calendarDate"))
    if day is None:
        return False
    heart_rates = heart_rates_from_daily(summary)
    _note_days(ctx, day)
    await garmin_svc.store_heart_rate_series_and_detect(athlete_id, db, day, heart_rates)
    has_hr = bool(heart_rates["heartRateValues"])
    if has_hr:
        await asyncio.to_thread(_mark_via_api, db, "heart_rate_series", athlete_id, date=day.isoformat())
    payload = garmin_svc._daily_biometrics_from_garmin(day, None, None, heart_rates)
    if payload is None:
        if has_hr:
            # Only the series changed: retire the cached Heart rate / Body screens (the
            # biometrics save does this itself otherwise).
            from app.core.body_cache import bump_body_cache

            await bump_body_cache(athlete_id)
        return has_hr
    await asyncio.to_thread(lambda: process_and_save_biometrics(payload, athlete_id, db, skip_pmc_recalc=True, via_garmin_api=True))
    return True


async def save_sleep(db: Any, athlete_id: str, summary: dict[str, Any], ctx: dict[str, Any] | None = None) -> bool:
    day = _day(summary.get("calendarDate"))
    if day is None:
        return False
    wrote = False
    _note_days(ctx, day)
    segments = sleep_stage_segments(summary)
    if segments:
        await asyncio.to_thread(garmin_svc.save_sleep_stage_segments, athlete_id, db, day, segments)
        await asyncio.to_thread(_mark_via_api, db, "sleep_stage_segments", athlete_id, date=day.isoformat())
        wrote = True
    period_days = {day.isoformat()}
    naps = naps_from_sleep(summary)
    if naps:
        offset_min = await asyncio.to_thread(garmin_svc._athlete_offset_min, db, athlete_id)
        nap_days = await asyncio.to_thread(garmin_svc.save_garmin_naps, athlete_id, db, naps, offset_min)
        period_days.update(d for d in (nap_days or []) if isinstance(d, str))
        _note_days(ctx, *period_days)
        wrote = True
    payload = garmin_svc._daily_biometrics_from_garmin(day, shape_sleep(summary), None, None)
    if payload is not None:
        await asyncio.to_thread(lambda: process_and_save_biometrics(payload, athlete_id, db, skip_pmc_recalc=True, via_garmin_api=True))
        wrote = True
    if wrote:
        # The night's session (and naps) in sleep_periods, written by the saves above.
        await asyncio.to_thread(_mark_via_api, db, "sleep_periods", athlete_id, date=sorted(period_days))
    return wrote


async def save_hrv(db: Any, athlete_id: str, summary: dict[str, Any], ctx: dict[str, Any] | None = None) -> bool:
    day = _day(summary.get("calendarDate"))
    if day is None:
        return False
    payload: DailyBiometrics | None = garmin_svc._daily_biometrics_from_garmin(
        day, None, {"hrvSummary": {"lastNightAvg": _num(summary.get("lastNightAvg"))}}, None
    )
    if payload is None:
        return False
    _note_days(ctx, day)
    await asyncio.to_thread(lambda: process_and_save_biometrics(payload, athlete_id, db, skip_pmc_recalc=True, via_garmin_api=True))
    return True


async def save_body_comp(db: Any, athlete_id: str, summary: dict[str, Any], ctx: dict[str, Any] | None = None) -> bool:
    from app.services.weight import save_garmin_weigh_ins

    row = weigh_in_from_body_comp(summary)  # carries the via_garmin_api marker
    if row is None:
        return False
    _note_days(ctx, row["date"])
    n = await asyncio.to_thread(save_garmin_weigh_ins, db, athlete_id, [row])
    if n:
        from app.core.cache_invalidation import invalidate_athlete_caches

        await invalidate_athlete_caches(athlete_id, profile=True)
    return bool(n)


async def save_skin_temp(db: Any, athlete_id: str, summary: dict[str, Any], ctx: dict[str, Any] | None = None) -> bool:
    day = _day(summary.get("calendarDate"))
    sleep = skin_temp_sleep_shape(summary)
    if day is None or sleep is None:
        return False
    payload = garmin_svc._daily_biometrics_from_garmin(day, sleep, None, None)
    if payload is None or payload.skin_temp_deviation_c is None:  # out of bounds
        return False
    _note_days(ctx, day)
    await asyncio.to_thread(lambda: process_and_save_biometrics(payload, athlete_id, db, skip_pmc_recalc=True, via_garmin_api=True))
    return True


def _parse_ts(v: Any) -> datetime | None:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    if not isinstance(v, str) or not v:
        return None
    try:
        parsed = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:  # expected: unparseable timestamp
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _sleep_nights(db: Any, athlete_id: str, days: list[date]) -> list[dict[str, Any]]:
    """Garmin's own main sleep for each of ``days`` (its ``sleep_periods`` row, not the
    merged biometrics window, which can be another provider's): ``{date, bedtime, wakeup,
    spo2_locked}``. ``spo2_locked``: the day already has an SpO2 from Garmin, or one of
    unrecorded origin (older rows without ``metric_sources``), which pulseOx leaves alone."""
    iso = [d.isoformat() for d in days]
    periods = (
        db.table("sleep_periods")
        .select("date,started_at,ended_at,is_nap")
        .eq("athlete_id", athlete_id)
        .eq("source", PROVIDER)
        .in_("date", iso)
        .execute()
    )
    windows: dict[date, tuple[datetime, datetime]] = {}
    for row in getattr(periods, "data", None) or []:
        day = _day(row.get("date"))
        bed, wake = _parse_ts(row.get("started_at")), _parse_ts(row.get("ended_at"))
        if row.get("is_nap") or day is None or bed is None or wake is None or wake <= bed:
            continue
        best = windows.get(day)
        if best is None or (wake - bed) > (best[1] - best[0]):
            windows[day] = (bed, wake)
    if not windows:
        return []
    bios = (
        db.table("biometrics")
        .select("date,spo2_pct,metric_sources")
        .eq("athlete_id", athlete_id)
        .in_("date", [d.isoformat() for d in windows])
        .execute()
    )
    locked: set[date] = set()
    for row in getattr(bios, "data", None) or []:
        day = _day(row.get("date"))
        src = (row.get("metric_sources") or {}).get("spo2_pct")
        if day is not None and row.get("spo2_pct") is not None and src in (PROVIDER, None):
            locked.add(day)
    return [
        {"date": day, "bedtime": bed, "wakeup": wake, "spo2_locked": day in locked}
        for day, (bed, wake) in sorted(windows.items())
    ]


async def save_pulse_ox(db: Any, athlete_id: str, summary: dict[str, Any], ctx: dict[str, Any] | None = None) -> bool:
    """SpO2 during sleep from a pulseOx summary, for nights whose ``sleeps`` summary carried
    none (``timeOffsetSleepSpo2`` missing or empty). A Garmin sleep value already stored
    wins and is left alone; another provider's value is settled by source priority.

    The summary's samples can span two nights, so the night ending on ``calendarDate``
    and the next one are both checked, against Garmin's own sleep window. A value is
    written only when the samples cover the night (MIN_SLEEP_SPO2_COVERAGE), so a partial
    chunk never stores a partial average. A pulseOx summary that arrives before its
    night's ``sleeps`` finds no window and is skipped; that night's sleep summary
    normally carries the SpO2 itself (``timeOffsetSleepSpo2``). Without storing the
    samples, this is a best-effort fallback, not a guarantee.
    """
    if summary.get("onDemand"):  # spot checks, not a sleep average
        return False
    day = _day(summary.get("calendarDate"))
    samples = _spo2_samples(summary)
    if day is None or not samples:
        return False
    nights = await asyncio.to_thread(_sleep_nights, db, athlete_id, [day, day + timedelta(days=1)])
    wrote = False
    for night in nights:
        if night["spo2_locked"]:
            continue
        spo2 = sleep_spo2_from_pulse_ox(samples, night["bedtime"], night["wakeup"])
        if spo2 is None:
            continue
        payload = garmin_svc._daily_biometrics_from_garmin(
            night["date"], {"dailySleepDTO": {"averageSpO2Value": spo2}}, None, None
        )
        if payload is None or payload.spo2_pct is None:  # out of bounds
            continue
        _note_days(ctx, night["date"])
        await asyncio.to_thread(lambda p=payload: process_and_save_biometrics(p, athlete_id, db, skip_pmc_recalc=True, via_garmin_api=True))
        wrote = True
    return wrote


async def save_manually_updated_activity(
    db: Any, athlete_id: str, summary: dict[str, Any], ctx: dict[str, Any] | None = None
) -> str | None:
    return await save_activity(db, athlete_id, summary, ctx, user_edit=True)


_SAVERS = {
    "activities": save_activity,
    "manuallyUpdatedActivities": save_manually_updated_activity,
    DETAIL_TYPE: save_activity_details,
    "dailies": save_daily,
    "sleeps": save_sleep,
    "hrv": save_hrv,
    "bodyComps": save_body_comp,
    "skinTemp": save_skin_temp,
    "pulseOx": save_pulse_ox,
    "pulseox": save_pulse_ox,
}


# --------------------------------------------------------------------------
# Notification processing
# --------------------------------------------------------------------------

def summary_types_in(payload: Any) -> list[str]:
    """The data summary types in a notification body that this module stores."""
    if not isinstance(payload, dict):
        return []
    return [k for k in HANDLED_TYPES if isinstance(payload.get(k), list) and payload.get(k)]


async def _entries_for(
    summary_type: str, entry: dict[str, Any], access_token: str | None
) -> list[dict[str, Any]]:
    """The summaries one notification entry stands for: itself (push) or the fetched list (ping)."""
    if summary_type == FILE_TYPE or "callbackURL" not in entry:
        return [entry]
    if not access_token:
        # Never fetch without the bearer token (Garmin would refuse it anyway): fail the
        # entry so the webhook job retries it once a refresh works again.
        raise GarminNoAccessToken("no access token for a ping callback")
    return await _fetch_callback_summaries(entry["callbackURL"], access_token)


# One ingest at a time per athlete in this process. Garmin sends activities,
# activityDetails and activityFiles for the same activity as separate POSTs, often within
# milliseconds; run concurrently, both could miss the new row and race to insert it.
# (Across replicas a duplicate insert surfaces as a unique violation, retried as an
# update by _save_with_retry. Daily biometrics are serialized per athlete and day across
# replicas by process_and_save_biometrics itself, and written as a field-level merge.)
_athlete_locks: dict[tuple[int, str], asyncio.Lock] = {}


def _athlete_lock(athlete_id: str) -> asyncio.Lock:
    # Keyed by event loop too: an asyncio.Lock belongs to one loop.
    key = (id(asyncio.get_running_loop()), athlete_id)
    lock = _athlete_locks.get(key)
    if lock is None:
        lock = _athlete_locks[key] = asyncio.Lock()
    return lock


async def _save_with_retry(saver, *args) -> Any:
    """Run a saver; retry once on a non-HTTP error. Another replica can insert the same
    workout at the same moment, which surfaces as a unique-key violation. On the second
    try the row exists and the save becomes an update."""
    try:
        return await saver(*args)
    except (httpx.HTTPError, GarminCallbackRejected):
        raise
    except Exception:
        await asyncio.sleep(0.5)
        return await saver(*args)


async def _debrief_after_delay(db: Any, athlete_id: str, workout_id: str) -> None:
    """In-process fallback when the delayed debrief job couldn't be stored: the debrief of a
    device activity whose details / file haven't come. post_workout_debrief claims each
    workout once, so it is a no-op when the details already sent it."""
    from app.services.coach_notifications import post_workout_debrief

    await asyncio.sleep(DEBRIEF_FALLBACK_DELAY_S)
    await post_workout_debrief(db, athlete_id, workout_id)


async def _drop_stream_caches(athlete_id: str, workout_ids: set[str]) -> None:
    """New streams / laps: retire the cached activity detail (``detail:`` / ``zones:workout:``
    via the zones version) and the cached raw streams of those workouts."""
    from app.core.cache_invalidation import invalidate_athlete_caches
    from app.core.redis import get_redis

    await invalidate_athlete_caches(athlete_id, workouts=True)
    r = get_redis()
    if r is None or not workout_ids:
        return
    try:
        await r.delete(*(f"streams:{athlete_id}:{wid}" for wid in sorted(workout_ids)))
    except Exception:  # noqa: BLE001 - expires on its TTL
        logger.warning("[garmin.ingest] streams cache delete failed athlete_id=%s", athlete_id, exc_info=True)


async def _finish_athlete(db: Any, athlete_id: str, ctx: dict[str, Any]) -> None:
    """After a notification: day strain for each workout day, one TSS + PMC rebuild, cache
    invalidation for replaced streams, then the post-workout debrief (which then sees the
    scored workout). A device activity's bare summary waits for its details / file
    (DEBRIEF_FALLBACK_DELAY_S at most)."""
    workouts: dict[str, datetime] = ctx.get("workouts") or {}
    if workouts:
        from app.services.processing import _refresh_daily_strain_for_instant_sync

        seen_days: set[str] = set()
        for started in workouts.values():
            key = started.date().isoformat()
            if key in seen_days:
                continue
            seen_days.add(key)
            try:
                await asyncio.to_thread(_refresh_daily_strain_for_instant_sync, db, athlete_id, started)
            except Exception as exc:
                logger.warning("[garmin.ingest] day strain refresh failed athlete_id=%s error=%s", athlete_id, type(exc).__name__)
    try:
        await garmin_svc._recompute_tss_and_pmc(athlete_id, db)
    except Exception as exc:
        logger.warning("[garmin.ingest] PMC recompute failed athlete_id=%s error=%s", athlete_id, type(exc).__name__)
    if ctx.get("streams_changed"):
        await _drop_stream_caches(athlete_id, set(ctx["streams_changed"]))
    now: set[str] = set(ctx.get("debrief_now") or ())
    later: set[str] = set(ctx.get("debrief_later") or ()) - now
    if now or later:
        from app.services.background import spawn as spawn_background
        from app.services.coach_notifications import post_workout_debrief

        # Checks recency and claims each workout once, so a redelivery never re-notifies.
        for workout_id in sorted(now):
            spawn_background(post_workout_debrief(db, athlete_id, workout_id))
        if later:
            from app.services import garmin_official_jobs as jobs

            for workout_id in sorted(later):
                # Durable: a restart before it is due doesn't lose it.
                if not await asyncio.to_thread(jobs.enqueue_debrief, db, athlete_id, workout_id):
                    spawn_background(_debrief_after_delay(db, athlete_id, workout_id))


async def _keep_activity_file(entry: dict[str, Any], connection_id: Any = None) -> None:
    from app.services import garmin_official_jobs as jobs

    await jobs.enqueue_activity_file(entry, connection_id=connection_id)


async def process_notification(
    payload: dict[str, Any], db: Any, *, failed: dict[str, list[dict[str, Any]]] | None = None
) -> dict[str, int]:
    """Store every summary in one (already verified, deduped) notification body.

    Runs from the webhook's durable job (garmin_official_jobs) after the webhook has
    answered 200. A failing entry is logged (ids only) and skipped; the rest of the batch
    still goes in. ``failed``, when given, collects the failing entries by summary type
    (the job retries just those). Returns counts (``saved``, ``skipped``, ``failed``) for
    tests and logs. An activity file that can't be stored yet is kept for a retry (counted
    as skipped here).

    Permissions and the connection generation are enforced: an entry whose summary type
    the connection doesn't grant is skipped without fetching it, and every write re-checks
    the connection right before it happens (a disconnect or permission withdrawal while the
    batch runs stops the rest of it).
    """
    stats = {"saved": 0, "skipped": 0, "failed": 0}
    users: dict[str, dict[str, Any] | None] = {}
    ctxs: dict[str, dict[str, Any]] = {}
    ignored = [k for k in IGNORED_TYPES if isinstance(payload, dict) and payload.get(k)]
    if ignored:
        logger.info("[garmin.ingest] acknowledged, not stored: %s", ",".join(ignored))
    for summary_type in summary_types_in(payload):
        for entry in payload[summary_type]:
            if not isinstance(entry, dict):
                stats["skipped"] += 1
                continue
            uid = str(entry.get("userId") or "")
            try:
                if uid not in users:
                    users[uid] = await get_garmin_user(db, uid)
                user = users[uid]
                if user is None:
                    stats["skipped"] += 1
                    continue
                athlete_id = user["athlete_id"]
                connection_id = user.get("connection_id")
                permission = permission_for(summary_type)
                if not _granted(user, permission):
                    stats["skipped"] += 1
                    continue
                ctx = ctxs.setdefault(
                    athlete_id,
                    {"garmin_user_id": uid, "connection_id": connection_id, "consented_at": user.get("consented_at")},
                )
                token = user.get("access_token")
                if summary_type == FILE_TYPE:
                    # Takes the athlete lock itself, only around its writes (not the download).
                    outcome = await save_activity_file(db, athlete_id, token, entry, ctx, connection_id=connection_id)
                    if outcome in (FILE_WAIT, FILE_RETRY):
                        await _keep_activity_file(entry, connection_id)
                    ok = outcome == FILE_SAVED
                    stats["saved" if ok else "skipped"] += 1
                    ctx["touched"] = ctx.get("touched") or ok
                    continue
                summaries = await _entries_for(summary_type, entry, token)
                saver = _SAVERS[summary_type]
                for summary in summaries:
                    async with _athlete_lock(athlete_id):
                        if not await _may_write(db, athlete_id, connection_id, permission):
                            ok = False
                        else:
                            written = _new_write_scope(ctx)
                            try:
                                ok = await _save_with_retry(saver, db, athlete_id, summary, ctx)
                            except Exception:
                                # Part of it may be stored: the same check (and undo).
                                if written["workouts"] or written["days"]:
                                    await _confirm_write(db, athlete_id, ctx, permission, written)
                                raise
                            finally:
                                ctx.pop("_written", None)
                            # Re-checked after the write: a purge may have run meanwhile.
                            if ok and not await _confirm_write(db, athlete_id, ctx, permission, written):
                                ok = False
                    stats["saved" if ok else "skipped"] += 1
                    ctx["touched"] = ctx.get("touched") or bool(ok)
            except Exception as exc:
                stats["failed"] += 1
                if failed is not None:
                    failed.setdefault(summary_type, []).append(entry)
                # Ids and the error class only: the exception text could quote payload values.
                logger.warning(
                    "[garmin.ingest] %s entry failed summary_id=%s error=%s",
                    summary_type, entry.get("summaryId"), type(exc).__name__,
                )
    for athlete_id, ctx in ctxs.items():
        if ctx.get("touched"):
            # "Last data from Garmin" only moves when something was stored (once per athlete
            # per notification), so a batch that failed or was skipped doesn't look fresh.
            await asyncio.to_thread(_mark_push, db, athlete_id, ctx.get("connection_id"))
            await _finish_athlete(db, athlete_id, ctx)
    logger.info(
        "[garmin.ingest] notification done types=%s saved=%d skipped=%d failed=%d",
        ",".join(summary_types_in(payload)), stats["saved"], stats["skipped"], stats["failed"],
    )
    return stats


async def retry_activity_file(db: Any, entry: dict[str, Any], connection_id: Any = None) -> str:
    """Try a kept activity file again (garmin_official_jobs); on success, refresh day strain,
    the PMC and caches like a notification would. Returns save_activity_file's outcome.

    ``connection_id``: the generation the file was received on (None: a legacy connection
    without one, or a file kept before generations existed). A file from an older
    connection, or whose connection no longer shares activities, is dropped."""
    uid = str(entry.get("userId") or "")
    user = await get_garmin_user(db, uid)
    if user is None:
        return FILE_DROPPED
    if user.get("connection_id") != connection_id or not _granted(user, garmin_official.PERMISSION_ACTIVITY):
        logger.info("[garmin.ingest] kept activity file from an older connection or withdrawn permission; dropped")
        return FILE_DROPPED
    athlete_id = user["athlete_id"]
    ctx: dict[str, Any] = {
        "garmin_user_id": uid, "connection_id": connection_id, "consented_at": user.get("consented_at"),
    }
    outcome = await save_activity_file(
        db, athlete_id, user.get("access_token"), entry, ctx, connection_id=connection_id
    )
    if outcome == FILE_SAVED:
        await _finish_athlete(db, athlete_id, ctx)
    return outcome


# --------------------------------------------------------------------------
# Backfill
# --------------------------------------------------------------------------

def backfill_windows(start: datetime, end: datetime) -> list[tuple[int, int]]:
    """``[start, end)`` as epoch-second windows no longer than BACKFILL_MAX_WINDOW."""
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    out: list[tuple[int, int]] = []
    cur = start
    while cur < end:
        nxt = min(end, cur + BACKFILL_MAX_WINDOW)
        out.append((int(cur.timestamp()), int(nxt.timestamp())))
        cur = nxt
    return out


async def request_backfill(
    db: Any, athlete_id: str, summary_type: str, start: datetime, end: datetime
) -> list[int]:
    """Ask Garmin to re-send ``summary_type`` history for ``[start, end)``.

    Garmin answers 202 and later delivers the data through the normal push/ping webhook,
    so nothing is stored here. A 409 means that range was already requested (counted as
    accepted). Off unless GARMIN_BACKFILL_ENABLED (not every API tier has backfill; see
    Garmin developer docs, private). The bearer token is refreshed first when it expires
    soon. Returns the HTTP status of each window's request.
    """
    if not settings.GARMIN_BACKFILL_ENABLED:
        raise GarminBackfillDisabled("Garmin backfill is disabled (GARMIN_BACKFILL_ENABLED=false)")
    if summary_type not in BACKFILL_TYPES:
        raise ValueError(f"unsupported backfill summary type: {summary_type}")
    try:
        token = await garmin_official.get_valid_access_token(db, athlete_id)
    except garmin_official.GarminTokenRevoked as exc:
        raise LookupError("athlete's Garmin grant was revoked") from exc
    if not token:
        raise LookupError("athlete has no official Garmin connection")
    base = settings.GARMIN_API_BASE.rstrip("/") + "/wellness-api/rest"
    statuses: list[int] = []
    async with httpx.AsyncClient(timeout=CALLBACK_TIMEOUT_S) as client:
        for lo, hi in backfill_windows(start, end):
            resp = await client.get(
                f"{base}/backfill/{summary_type}",
                params={"summaryStartTimeInSeconds": lo, "summaryEndTimeInSeconds": hi},
                headers={"Authorization": f"Bearer {token}"},
            )
            statuses.append(resp.status_code)
            if resp.status_code not in (200, 202, 409):
                logger.warning(
                    "[garmin.backfill] %s request failed status=%d athlete_id=%s",
                    summary_type, resp.status_code, athlete_id,
                )
    return statuses
