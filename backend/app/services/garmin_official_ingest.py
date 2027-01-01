"""Garmin Connect Developer Program (official API) data ingestion: push and ping notifications.

Garmin delivers data to ``POST /v1/sync/garmin/webhook`` (HMAC-checked) or
``POST /v1/sync/garmin/webhook/<GARMIN_WEBHOOK_PATH_TOKEN>`` (``routers/sync.py``). Each notification body is a JSON object keyed by summary type,
for example ``{"dailies": [...], "sleeps": [...]}``. Each entry comes in one of two forms:

* **PUSH**: the summary itself, inline (``userId``, ``summaryId``, data fields).
* **PING**: ``{"userId", "callbackURL", ...}``. We fetch ``callbackURL`` (an
  ``apis.garmin.com`` URL with a short-lived pull token) with the user's OAuth2 bearer
  token. Summaries come back as a JSON list, and an activity file comes back as the raw FIT file.

The Starter tier is push/ping only: Garmin sends data as the user syncs a device. Older
history is not available. ``request_backfill`` asks Garmin to re-send history
(higher API tiers only) and is gated by ``GARMIN_BACKFILL_ENABLED`` (default off).

Each summary type goes through the same save paths as the ``garminconnect`` poll
(``services/garmin.py``), with source ``'garmin'`` so canonical merge and dedupe treat the
data the same way:

=======================  =========================================================
``activities``           ``workouts`` (process_and_save_workout) + ``device_name``
``manuallyUpdatedActivities``  same as activities
``activityDetails``      the workout + Strava-shaped ``activity_streams`` + HR zones
``activityFiles``        FIT (ping only) -> streams + laps on the stored workout
``dailies``              resting HR -> ``biometrics``; HR samples -> ``heart_rate_series``
``sleeps``               ``biometrics`` sleep fields + ``sleep_periods`` (+ naps) +
                         ``sleep_stage_segments``
``hrv``                  ``biometrics.hrv_rmssd`` (last-night average)
``bodyComps``            ``weigh_ins`` (save_garmin_weigh_ins)
``skinTemp``             ``biometrics.skin_temp_deviation_c`` (``avgDeviationCelsius``)
``pulseOx`` / ``pulseox``  ``biometrics.spo2_pct`` (fallback): mean of the samples covering
                         Garmin's sleep window, only when no Garmin sleep SpO2 is stored
=======================  =========================================================

The poll read SpO2 and skin temperature change from ``get_sleep_data``. The Health API
splits them: SpO2 during sleep comes on ``sleeps`` (``timeOffsetSleepSpo2``) and, for some
devices or delivery orders, only on ``pulseOx``; skin temperature comes only on ``skinTemp``.

Other types (``epochs``, ``stressDetails``, ``userMetrics``, ``respiration``,
``healthSnapshot`` ...) are acknowledged and not stored. The poll never stored them either
(no column, nothing in Astraphe AI reads them). ``deregistrations`` and ``userPermissionsChange`` are account events,
handled by the OAuth / connection code, not here.

Privacy: log lines carry counts, summary types and ids only. Never log payload health
values (heart rate, sleep, weight, HRV, location).

Every write is an idempotent upsert keyed by Garmin ids or (athlete, source, date), so a
redelivered or re-pinged summary changes nothing.
"""
from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

import httpx

from app.config import settings
from app.models.biometrics import DailyBiometrics
from app.models.workout import WorkoutPayload
from app.services import garmin as garmin_svc
from app.services.processing import process_and_save_biometrics, process_and_save_workout
from app.services.token_crypto import decrypt_oauth_row

logger = logging.getLogger(__name__)

PROVIDER = garmin_svc.PROVIDER  # 'garmin'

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
# Account events belong to the connection code (U8), not data ingestion.
ACCOUNT_EVENT_TYPES = ("deregistrations", "userPermissionsChange")

# Summary types request_backfill accepts (Health API + Activity API names).
BACKFILL_TYPES = frozenset({
    "dailies", "epochs", "sleeps", "bodyComps", "stressDetails", "userMetrics", "pulseOx",
    "respiration", "healthSnapshot", "hrv", "bloodPressures", "skinTemp",
    "activities", "activityDetails",
})
# Garmin caps one backfill request's time range; longer ranges are split.
BACKFILL_MAX_WINDOW = timedelta(days=90)

MAX_CALLBACK_JSON_BYTES = 16 * 1024 * 1024
MAX_CALLBACK_FIT_BYTES = garmin_svc.MAX_FIT_BYTES
CALLBACK_TIMEOUT_S = 30.0

# Ping callback fetch: retries for transient failures (timeouts, 429, 5xx). A failure
# after the 200 is final (Garmin doesn't redeliver an acknowledged notification).
CALLBACK_RETRY_DELAYS_S = (2.0, 10.0)
# An activity FIT file can arrive a moment before its activity summary (separate POSTs).
FILE_WAIT_FOR_SUMMARY_DELAYS_S = (5.0, 15.0, 30.0)

# All-day heart rate: Garmin's dailies carry ~15 s samples; the poll path stores Garmin
# Connect's 2-minute averages, which detection and day strain are tuned for.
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


# --------------------------------------------------------------------------
# Users and tokens
# --------------------------------------------------------------------------

def get_garmin_user(db: Any, garmin_user_id: Any) -> dict[str, Any] | None:
    """``{"athlete_id", "access_token"}`` for a Garmin API user id, or None when not linked.

    TODO(U8): use the Garmin OAuth2 token helper from the connect flow once it lands (it
    also refreshes an expired access token). Until then this reads the stored token as is;
    an expired one makes the callback fetch fail with 401, which is logged and skipped.
    """
    if garmin_user_id in (None, ""):
        return None
    res = (
        db.table("oauth_tokens")
        .select("athlete_id,access_token")
        .eq("provider", PROVIDER)
        .eq("external_user_id", str(garmin_user_id))
        .execute()
    )
    rows = getattr(res, "data", None) or []
    if not rows:
        return None
    row = decrypt_oauth_row(rows[0]) or {}
    if not row.get("athlete_id"):
        return None
    return {"athlete_id": row["athlete_id"], "access_token": row.get("access_token")}


# --------------------------------------------------------------------------
# Ping callbacks
# --------------------------------------------------------------------------

def _allowed_callback_hosts() -> set[str]:
    raw = settings.GARMIN_CALLBACK_HOSTS or ""
    return {h.strip().lower() for h in raw.split(",") if h.strip()}


def validate_callback_url(url: Any) -> str:
    """The URL if it is https on an allowed Garmin host; else GarminCallbackRejected.

    The URL comes from the (HMAC-verified) notification body, but we still never send the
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
    Garmin names manually entered activities' device "unknown": that is no device."""
    name = summary.get("deviceName")
    if not isinstance(name, str):
        return None
    name = name.strip()[:100]
    if not name or name.lower() == "unknown":
        return None
    return name


def _record_device(db: Any, garmin_user_id: Any, device_name: str | None) -> None:
    """Remember the athlete's latest Garmin device on the connection, for "Garmin [device]"
    attribution on health screens. Best effort."""
    if not device_name or garmin_user_id in (None, ""):
        return
    from app.services import garmin_official

    try:
        garmin_official.record_device_model(db, str(garmin_user_id), device_name)
    except Exception:
        logger.warning("[garmin.ingest] device model update failed", exc_info=True)


def build_activity_payload(summary: dict[str, Any]) -> WorkoutPayload | None:
    """An Activity API activity summary as a WorkoutPayload (None if unusable)."""
    activity_id = activity_id_of(summary)
    started = _epoch(summary.get("startTimeInSeconds"))
    if activity_id is None or started is None:
        return None
    if summary.get("isParent"):
        # A multisport parent: its legs arrive as their own activities (parentSummaryId).
        return None
    duration = garmin_svc._round_int(summary.get("durationInSeconds"))
    try:
        garmin_id = int(activity_id)
    except (TypeError, ValueError):  # expected: non-numeric id
        garmin_id = None
    elevation = _num(summary.get("totalElevationGainInMeters"))
    calories = _num(summary.get("activeKilocalories"))
    type_key = summary.get("activityType")
    if isinstance(type_key, dict):
        type_key = type_key.get("typeKey")
    return WorkoutPayload(
        source=PROVIDER,
        external_id=str(activity_id),
        garmin_activity_id=garmin_id,
        sport=garmin_svc.map_garmin_connect_sport(str(type_key or "")),
        started_at=started,
        ended_at=started + timedelta(seconds=duration) if duration else None,
        duration_seconds=duration,
        distance_m=_num(summary.get("distanceInMeters")),
        elevation_gain_m=elevation,
        calories=calories,
        avg_power_w=garmin_svc._round_int(summary.get("averagePowerInWatts")),
        norm_power_w=garmin_svc._round_int(summary.get("normalizedPowerInWatts")),
        avg_hr=garmin_svc._round_int(summary.get("averageHeartRateInBeatsPerMinute")),
        max_hr=garmin_svc._round_int(summary.get("maxHeartRateInBeatsPerMinute")),
        avg_pace_sec_km=garmin_svc._avg_pace_sec_km_from_speed(summary.get("averageSpeedInMetersPerSecond")),
        title=summary.get("activityName") or None,
    )


def streams_from_samples(samples: list[dict[str, Any]] | None) -> dict[str, list]:
    """Activity-details ``samples`` as Strava-shaped streams (the shape garmin.py's FIT path
    produces), so charts, zones and TSS treat them the same way."""
    rows = sorted(
        (s for s in (samples or []) if isinstance(s, dict) and _num(s.get("startTimeInSeconds")) is not None),
        key=lambda s: _num(s.get("startTimeInSeconds")),
    )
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


def shape_sleep(summary: dict[str, Any]) -> dict[str, Any]:
    """A Health API sleep summary in garminconnect ``get_sleep_data`` shape."""
    start = _num(summary.get("startTimeInSeconds"))
    deep = _num(summary.get("deepSleepDurationInSeconds")) or 0
    light = _num(summary.get("lightSleepDurationInSeconds")) or 0
    rem = _num(summary.get("remSleepInSeconds")) or 0
    awake = _num(summary.get("awakeDurationInSeconds")) or 0
    asleep = (deep + light + rem) or (_num(summary.get("durationInSeconds")) or 0)
    segments = sleep_stage_segments(summary)
    end = None
    if segments:
        end = max(s["end_at"] for s in segments).timestamp()
    elif start is not None:
        unmeasurable = _num(summary.get("unmeasurableSleepInSeconds")) or 0
        end = start + asleep + awake + unmeasurable
    dto = {
        "sleepTimeSeconds": asleep or None,
        "deepSleepSeconds": deep if summary.get("deepSleepDurationInSeconds") is not None else None,
        "lightSleepSeconds": light if summary.get("lightSleepDurationInSeconds") is not None else None,
        "remSleepSeconds": rem if summary.get("remSleepInSeconds") is not None else None,
        "awakeSleepSeconds": awake if summary.get("awakeDurationInSeconds") is not None else None,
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
    }


# --------------------------------------------------------------------------
# Savers (one summary each). Return True when something was written.
# --------------------------------------------------------------------------

def _set_device_name(db: Any, workout_id: str, device_name: str | None) -> None:
    if not device_name:
        return
    try:
        # Only on a row whose own source is Garmin: a Garmin activity merged into a
        # Strava/WHOOP-sourced row must not label that row "Garmin [device]".
        db.table("workouts").update({"device_name": device_name}).eq("id", workout_id).eq(
            "source", PROVIDER
        ).execute()
    except Exception:
        logger.warning("[garmin.ingest] device_name update failed workout_id=%s", workout_id, exc_info=True)


def _note_workout(ctx: dict[str, Any] | None, workout_id: str, started: datetime) -> None:
    """Remember a saved workout for the end-of-notification strain refresh and debrief."""
    if ctx is not None:
        ctx.setdefault("workouts", {})[workout_id] = started


async def save_activity(
    db: Any, athlete_id: str, summary: dict[str, Any], ctx: dict[str, Any] | None = None
) -> str | None:
    """Store an activity summary; returns the workout id (None if skipped)."""
    payload = build_activity_payload(summary)
    if payload is None:
        return None
    workout_id = await process_and_save_workout(
        payload, athlete_id, db, skip_tss_recalc=True, skip_daily_strain_refresh=True
    )
    if not workout_id:
        return None
    device = device_name_of(summary)
    await asyncio.to_thread(_set_device_name, db, str(workout_id), device)
    await asyncio.to_thread(_record_device, db, summary.get("userId"), device)
    _note_workout(ctx, str(workout_id), payload.start_time)
    return str(workout_id)


async def save_activity_details(
    db: Any, athlete_id: str, detail: dict[str, Any], ctx: dict[str, Any] | None = None
) -> bool:
    """Store an activity-details summary: the workout (from its ``summary``) plus streams."""
    summary = dict(detail.get("summary") or {})
    summary.setdefault("activityId", detail.get("activityId"))
    summary.setdefault("summaryId", detail.get("summaryId"))
    payload = build_activity_payload(summary)
    if payload is None:
        return False
    workout_id = await process_and_save_workout(
        payload, athlete_id, db, skip_tss_recalc=True, skip_daily_strain_refresh=True
    )
    if not workout_id:
        return False
    workout_id = str(workout_id)
    device = device_name_of(summary)
    await asyncio.to_thread(_set_device_name, db, workout_id, device)
    await asyncio.to_thread(_record_device, db, detail.get("userId") or summary.get("userId"), device)
    _note_workout(ctx, workout_id, payload.start_time)
    streams = streams_from_samples(detail.get("samples"))
    if not streams:
        return True
    # Garmin doesn't order notifications: when streams are already stored (the FIT file,
    # or an earlier details push), keep them. The FIT file is the richer source, and a
    # re-sent details push would otherwise replace it with the coarser samples.
    if await asyncio.to_thread(garmin_svc._streams_already_stored, db, workout_id):
        return True
    saved = await asyncio.to_thread(garmin_svc._upsert_activity_streams, db, workout_id, athlete_id, streams)
    if saved:
        await asyncio.to_thread(
            garmin_svc._update_workout_hr_zones_from_streams,
            db, workout_id, athlete_id, streams, payload.duration_seconds, payload.workout_type,
        )
    return True


def _workout_id_for_activity(db: Any, athlete_id: str, activity_id: Any) -> str | None:
    try:
        garmin_id = int(activity_id)
    except (TypeError, ValueError):  # expected: non-numeric id
        return None
    res = (
        db.table("workouts").select("id").eq("athlete_id", athlete_id)
        .eq("garmin_activity_id", garmin_id).limit(1).execute()
    )
    rows = getattr(res, "data", None) or []
    return str(rows[0]["id"]) if rows else None


async def save_activity_file(
    db: Any, athlete_id: str, access_token: str | None, entry: dict[str, Any],
    ctx: dict[str, Any] | None = None,
) -> bool:
    """Download an activity's FIT file (ping) and store its streams and laps on the workout.

    The file is richer than ``activityDetails`` samples (laps, enhanced speed/altitude), so
    it replaces stored streams. Skipped when the activity summary hasn't been stored yet:
    Garmin sends the summary first, and an orphan file has nothing to attach to.
    """
    file_type = str(entry.get("fileType") or "FIT").upper()
    if file_type != "FIT":
        return False
    workout_id = await asyncio.to_thread(_workout_id_for_activity, db, athlete_id, activity_id_of(entry))
    for delay in FILE_WAIT_FOR_SUMMARY_DELAYS_S:
        if workout_id is not None:
            break
        # The summary is usually a separate POST landing moments later.
        await asyncio.sleep(delay)
        workout_id = await asyncio.to_thread(_workout_id_for_activity, db, athlete_id, activity_id_of(entry))
    if workout_id is None:
        # Also the case for a multisport parent's file: parents aren't stored as workouts.
        logger.info("[garmin.ingest] activity file without a stored activity; skipped summary_id=%s", entry.get("summaryId"))
        return False
    raw = await _fetch_callback(entry.get("callbackURL"), access_token, MAX_CALLBACK_FIT_BYTES)
    fit_bytes = raw if raw[8:12] == b".FIT" else garmin_svc._extract_fit_bytes(raw)
    if not fit_bytes:
        return False
    parsed = await asyncio.to_thread(garmin_svc._parse_fit, fit_bytes, activity_id_of(entry))
    if not parsed or not parsed.get("timestamps"):
        return False
    streams, laps = garmin_svc.fit_streams_and_laps(parsed, 0, len(parsed["timestamps"]))
    if await asyncio.to_thread(garmin_svc._upsert_activity_streams, db, workout_id, athlete_id, streams):
        row = await asyncio.to_thread(
            lambda: db.table("workouts").select("duration_seconds,sport").eq("id", workout_id).maybe_single().execute()
        )
        w = getattr(row, "data", None) or {}
        await asyncio.to_thread(
            garmin_svc._update_workout_hr_zones_from_streams,
            db, workout_id, athlete_id, streams, w.get("duration_seconds"), w.get("sport"),
        )
    if laps:
        await asyncio.to_thread(garmin_svc._persist_activity_laps, db, workout_id, athlete_id, laps)
    return True


async def save_daily(db: Any, athlete_id: str, summary: dict[str, Any], ctx: dict[str, Any] | None = None) -> bool:
    day = _day(summary.get("calendarDate"))
    if day is None:
        return False
    heart_rates = heart_rates_from_daily(summary)
    await garmin_svc.store_heart_rate_series_and_detect(athlete_id, db, day, heart_rates)
    payload = garmin_svc._daily_biometrics_from_garmin(day, None, None, heart_rates)
    if payload is None:
        return bool(heart_rates["heartRateValues"])
    await asyncio.to_thread(lambda: process_and_save_biometrics(payload, athlete_id, db, skip_pmc_recalc=True))
    return True


async def save_sleep(db: Any, athlete_id: str, summary: dict[str, Any], ctx: dict[str, Any] | None = None) -> bool:
    day = _day(summary.get("calendarDate"))
    if day is None:
        return False
    wrote = False
    segments = sleep_stage_segments(summary)
    if segments:
        await asyncio.to_thread(garmin_svc.save_sleep_stage_segments, athlete_id, db, day, segments)
        wrote = True
    naps = naps_from_sleep(summary)
    if naps:
        offset_min = await asyncio.to_thread(garmin_svc._athlete_offset_min, db, athlete_id)
        await asyncio.to_thread(garmin_svc.save_garmin_naps, athlete_id, db, naps, offset_min)
        wrote = True
    payload = garmin_svc._daily_biometrics_from_garmin(day, shape_sleep(summary), None, None)
    if payload is not None:
        await asyncio.to_thread(lambda: process_and_save_biometrics(payload, athlete_id, db, skip_pmc_recalc=True))
        wrote = True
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
    await asyncio.to_thread(lambda: process_and_save_biometrics(payload, athlete_id, db, skip_pmc_recalc=True))
    return True


async def save_body_comp(db: Any, athlete_id: str, summary: dict[str, Any], ctx: dict[str, Any] | None = None) -> bool:
    from app.services.weight import save_garmin_weigh_ins

    row = weigh_in_from_body_comp(summary)
    if row is None:
        return False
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
    await asyncio.to_thread(lambda: process_and_save_biometrics(payload, athlete_id, db, skip_pmc_recalc=True))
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
        await asyncio.to_thread(lambda p=payload: process_and_save_biometrics(p, athlete_id, db, skip_pmc_recalc=True))
        wrote = True
    return wrote


_SAVERS = {
    "activities": save_activity,
    "manuallyUpdatedActivities": save_activity,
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
    return await _fetch_callback_summaries(entry["callbackURL"], access_token)


# One ingest at a time per athlete in this process. Garmin sends activities,
# activityDetails and activityFiles for the same activity as separate POSTs, often within
# milliseconds; run concurrently, both could miss the new row and race to insert it.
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


async def _finish_athlete(db: Any, athlete_id: str, ctx: dict[str, Any]) -> None:
    """After a notification: day strain for each workout day, one TSS + PMC rebuild, then
    the post-workout debrief, which then sees the scored workout."""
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
    if workouts:
        from app.services.background import spawn as spawn_background
        from app.services.coach_notifications import post_workout_debrief

        for workout_id in workouts:
            # Checks recency and claims each workout once, so a redelivery never re-notifies.
            spawn_background(post_workout_debrief(db, athlete_id, workout_id))


async def process_notification(payload: dict[str, Any], db: Any) -> dict[str, int]:
    """Store every summary in one (already verified, deduped) notification body.

    Runs as a background task after the webhook has answered 200. A failing entry is
    logged (ids only) and skipped; the rest of the batch still goes in. Returns counts
    (``saved``, ``skipped``, ``failed``) for tests and logs.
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
                    users[uid] = await asyncio.to_thread(get_garmin_user, db, uid)
                user = users[uid]
                if user is None:
                    stats["skipped"] += 1
                    continue
                athlete_id = user["athlete_id"]
                ctx = ctxs.setdefault(athlete_id, {})
                token = user.get("access_token")
                if summary_type == FILE_TYPE:
                    async with _athlete_lock(athlete_id):
                        ok = await save_activity_file(db, athlete_id, token, entry, ctx)
                    stats["saved" if ok else "skipped"] += 1
                    ctx["touched"] = ctx.get("touched") or ok
                    continue
                summaries = await _entries_for(summary_type, entry, token)
                saver = _SAVERS[summary_type]
                for summary in summaries:
                    async with _athlete_lock(athlete_id):
                        ok = await _save_with_retry(saver, db, athlete_id, summary, ctx)
                    stats["saved" if ok else "skipped"] += 1
                    ctx["touched"] = ctx.get("touched") or bool(ok)
            except Exception as exc:
                stats["failed"] += 1
                # Ids and the error class only: the exception text could quote payload values.
                logger.warning(
                    "[garmin.ingest] %s entry failed summary_id=%s error=%s",
                    summary_type, entry.get("summaryId"), type(exc).__name__,
                )
    for athlete_id, ctx in ctxs.items():
        if ctx.get("touched"):
            await _finish_athlete(db, athlete_id, ctx)
    logger.info(
        "[garmin.ingest] notification done types=%s saved=%d skipped=%d failed=%d",
        ",".join(summary_types_in(payload)), stats["saved"], stats["skipped"], stats["failed"],
    )
    return stats


# --------------------------------------------------------------------------
# Backfill (higher API tiers only)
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
    accepted). Off unless GARMIN_BACKFILL_ENABLED: the Starter tier has no backfill.
    Returns the HTTP status of each window's request.
    """
    if not settings.GARMIN_BACKFILL_ENABLED:
        raise GarminBackfillDisabled("Garmin backfill is disabled (GARMIN_BACKFILL_ENABLED=false)")
    if summary_type not in BACKFILL_TYPES:
        raise ValueError(f"unsupported backfill summary type: {summary_type}")
    res = await asyncio.to_thread(
        lambda: db.table("oauth_tokens").select("access_token").eq("athlete_id", athlete_id)
        .eq("provider", PROVIDER).limit(1).execute()
    )
    rows = getattr(res, "data", None) or []
    token = (decrypt_oauth_row(rows[0]) or {}).get("access_token") if rows else None
    if not token:
        raise LookupError("athlete has no Garmin connection")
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
