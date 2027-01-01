"""Official Garmin (Connect Developer Program) push/ping ingestion.

Notifications are JSON objects keyed by summary type; each entry is the summary itself (push)
or ``{userId, callbackURL}`` (ping). The sample values below are made up.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient

from app.dependencies import get_admin_db
from app.main import app
from app.routers import sync as sync_router
from app.services import garmin_official_ingest as ing

T0 = 1_767_000_000  # 2025-12-29T09:20:00Z

ACTIVITY = {
    "userId": "g-user-1",
    "summaryId": "21047282990",
    "activityId": 21047282990,
    "activityName": "Morning Run",
    "durationInSeconds": 1800,
    "startTimeInSeconds": T0,
    "startTimeOffsetInSeconds": -18000,
    "activityType": "RUNNING",
    "averageHeartRateInBeatsPerMinute": 151,
    "maxHeartRateInBeatsPerMinute": 172,
    "averageSpeedInMetersPerSecond": 3.2,
    "activeKilocalories": 410,
    "deviceName": "Forerunner 965",
    "distanceInMeters": 5760.0,
    "totalElevationGainInMeters": 42.0,
    "manual": False,
}

ACTIVITY_DETAIL = {
    "userId": "g-user-1",
    "summaryId": "21047282990-detail",
    "activityId": 21047282990,
    "summary": {k: v for k, v in ACTIVITY.items() if k not in ("userId", "summaryId")},
    "samples": [
        {"startTimeInSeconds": T0, "heartRate": 120, "speedMetersPerSecond": 3.0, "stepsPerMinute": 170,
         "elevationInMeters": 10.0, "totalDistanceInMeters": 0.0, "latitudeInDegree": 42.36, "longitudeInDegree": -71.06},
        {"startTimeInSeconds": T0 + 1, "heartRate": 122, "speedMetersPerSecond": 3.1, "stepsPerMinute": 172,
         "elevationInMeters": 10.2, "totalDistanceInMeters": 3.1},
        {"startTimeInSeconds": T0 + 2, "heartRate": 125, "speedMetersPerSecond": 3.2, "stepsPerMinute": 174,
         "elevationInMeters": 10.4, "totalDistanceInMeters": 6.3, "latitudeInDegree": 42.3601, "longitudeInDegree": -71.0601},
    ],
}

DAILY = {
    "userId": "g-user-1",
    "summaryId": "x3a4f-6773a580",
    "calendarDate": "2025-12-29",
    "startTimeInSeconds": T0 - 33600,
    "durationInSeconds": 86400,
    "restingHeartRateInBeatsPerMinute": 48,
    "timeOffsetHeartRateSamples": {"0": 60, "15": 62, "30": 64, "120": 70, "135": 72},
}

SLEEP = {
    "userId": "g-user-1",
    "summaryId": "x3a4f-6772e9c0",
    "calendarDate": "2025-12-29",
    "durationInSeconds": 25200,
    "startTimeInSeconds": T0 - 30000,
    "startTimeOffsetInSeconds": -18000,
    "deepSleepDurationInSeconds": 5400,
    "lightSleepDurationInSeconds": 14400,
    "remSleepInSeconds": 5400,
    "awakeDurationInSeconds": 1200,
    "sleepLevelsMap": {
        "deep": [{"startTimeInSeconds": T0 - 30000, "endTimeInSeconds": T0 - 24600}],
        "light": [{"startTimeInSeconds": T0 - 24600, "endTimeInSeconds": T0 - 10200}],
        "rem": [{"startTimeInSeconds": T0 - 10200, "endTimeInSeconds": T0 - 4800}],
        "awake": [{"startTimeInSeconds": T0 - 4800, "endTimeInSeconds": T0 - 3600}],
    },
    "validation": "ENHANCED_TENTATIVE",
    "timeOffsetSleepSpo2": {"0": 95, "60": 97},
    "naps": [{"napDurationInSeconds": 1800, "napStartTimeInSeconds": T0 + 20000, "napOffsetInSeconds": -18000}],
}

HRV = {
    "userId": "g-user-1",
    "summaryId": "x3a4f-hrv",
    "calendarDate": "2025-12-29",
    "lastNightAvg": 62,
    "lastNight5MinHigh": 88,
    "startTimeOffsetInSeconds": -18000,
    "durationInSeconds": 25200,
    "startTimeInSeconds": T0 - 30000,
    "hrvValues": {"300": 58, "600": 64},
}

BODY_COMP = {
    "userId": "g-user-1",
    "summaryId": "x3a4f-bc-1",
    "measurementTimeInSeconds": T0,
    "measurementTimeOffsetInSeconds": -18000,
    "muscleMassInGrams": 33000,
    "boneMassInGrams": 3000,
    "bodyWaterInPercent": 58.0,
    "bodyFatInPercent": 15.2,
    "bodyMassIndex": 22.1,
    "weightInGrams": 70300,
}

CALLBACK = "https://apis.garmin.com/wellness-api/rest/dailies?uploadStartTimeInSeconds=1&uploadEndTimeInSeconds=2&token=pull"


def _run(coro):
    return asyncio.run(coro)


def _db_with_user(athlete_id="ath-1", token="tok-abc"):
    db = MagicMock()
    db.table.return_value.select.return_value.eq.return_value.eq.return_value.execute.return_value = SimpleNamespace(
        data=[{"athlete_id": athlete_id, "access_token": token}]
    )
    return db


@pytest.fixture
def stubs(monkeypatch):
    """Replace every save path with a recorder."""
    s = SimpleNamespace(
        workout=AsyncMock(return_value="w-1"),
        bio=MagicMock(),
        hr=AsyncMock(return_value=0),
        stages=MagicMock(return_value=4),
        naps=MagicMock(return_value=["2025-12-29"]),
        streams=MagicMock(return_value=True),
        zones=MagicMock(),
        laps=MagicMock(),
        weigh=MagicMock(return_value=1),
        pmc=AsyncMock(),
        debrief=MagicMock(),
        strain=MagicMock(return_value=0),
        stored=MagicMock(return_value=False),
        order=[],
    )
    s.pmc.side_effect = lambda *a: s.order.append("pmc")
    # Official connections by Garmin user id; tokens come back as stored (no refresh).
    s.users = {"g-user-1": {"athlete_id": "ath-1", "access_token": "tok-abc", "auth_method": "oauth2"}}
    s.mark_push = MagicMock()
    s.device_model = MagicMock()
    s.enqueue = AsyncMock(return_value=True)
    s.spawned = []
    monkeypatch.setattr(ing.garmin_official, "load_connection_by_garmin_user", lambda db, uid: s.users.get(uid))
    monkeypatch.setattr(
        ing.garmin_official, "get_valid_access_token", AsyncMock(side_effect=lambda db, aid, row=None: row["access_token"])
    )
    monkeypatch.setattr(ing.garmin_official, "mark_push_received", s.mark_push)
    # Write-time connection check (garmin_official.still_connected): connected unless a test
    # says otherwise. Calls are recorded as (athlete_id, connection_id, permission).
    s.connected = True
    s.connection_checks = []

    def _still_connected(db, athlete_id, connection_id, permission=None):
        s.connection_checks.append((athlete_id, connection_id, permission))
        return s.connected(athlete_id, connection_id, permission) if callable(s.connected) else s.connected

    monkeypatch.setattr(ing.garmin_official, "still_connected", _still_connected)
    # Post-write check (garmin_official.connection_state): still connected unless a test
    # says otherwise. Calls recorded as (athlete_id, connection_id, permission).
    s.after_write = True
    s.post_checks = []

    def _connection_state(db, athlete_id, connection_id, permission=None):
        s.post_checks.append((athlete_id, connection_id, permission))
        return s.after_write(athlete_id, connection_id, permission) if callable(s.after_write) else s.after_write

    monkeypatch.setattr(ing.garmin_official, "connection_state", _connection_state)
    s.undo = MagicMock(return_value={})
    monkeypatch.setattr(ing.garmin_official, "purge_garmin_data", s.undo)
    monkeypatch.setattr(ing.garmin_official, "_after_purge", AsyncMock())
    monkeypatch.setattr(ing.garmin_official, "record_device_model", s.device_model)
    import app.services.garmin_official_jobs as jobs

    monkeypatch.setattr(jobs, "acquire_file_download_slot", AsyncMock(return_value=True))
    monkeypatch.setattr(jobs, "enqueue_activity_file", s.enqueue)
    monkeypatch.setattr(ing, "CALLBACK_RETRY_DELAYS_S", (0, 0))
    monkeypatch.setattr(ing.garmin_svc, "_streams_already_stored", s.stored)
    import app.services.processing as processing

    monkeypatch.setattr(processing, "_refresh_daily_strain_for_instant_sync", s.strain)
    monkeypatch.setattr(ing, "process_and_save_workout", s.workout)
    monkeypatch.setattr(ing, "process_and_save_biometrics", s.bio)
    monkeypatch.setattr(ing.garmin_svc, "store_heart_rate_series_and_detect", s.hr)
    monkeypatch.setattr(ing.garmin_svc, "save_sleep_stage_segments", s.stages)
    monkeypatch.setattr(ing.garmin_svc, "save_garmin_naps", s.naps)
    monkeypatch.setattr(ing.garmin_svc, "_athlete_offset_min", lambda db, a: -300)
    monkeypatch.setattr(ing.garmin_svc, "_upsert_activity_streams", s.streams)
    monkeypatch.setattr(ing.garmin_svc, "_update_workout_hr_zones_from_streams", s.zones)
    monkeypatch.setattr(ing.garmin_svc, "_persist_activity_laps", s.laps)
    monkeypatch.setattr(ing.garmin_svc, "_recompute_tss_and_pmc", s.pmc)
    import app.services.weight as weight
    import app.services.background as background
    import app.core.cache_invalidation as ci

    monkeypatch.setattr(weight, "save_garmin_weigh_ins", s.weigh)
    monkeypatch.setattr(ci, "invalidate_athlete_caches", AsyncMock())

    import app.services.coach_notifications as coach_notifications

    async def post_workout_debrief(db, athlete_id, workout_id):
        return None

    monkeypatch.setattr(coach_notifications, "post_workout_debrief", post_workout_debrief)

    def _spawn(coro):
        s.spawned.append(coro.cr_code.co_name)
        coro.close()
        s.order.append("debrief")
        s.debrief()

    monkeypatch.setattr(background, "spawn", _spawn)
    return s


# ---------------------------------------------------------------------------
# Mapping


def test_activity_maps_to_workout_payload():
    p = ing.build_activity_payload(ACTIVITY)
    assert p.source == "garmin"
    assert p.external_id == "21047282990"
    assert p.garmin_activity_id == 21047282990
    assert p.workout_type == "run"
    assert p.start_time == datetime.fromtimestamp(T0, tz=timezone.utc)
    assert p.duration_seconds == 1800
    assert p.distance_m == 5760.0
    assert p.average_hr == 151 and p.max_hr == 172
    assert p.avg_pace_sec_km == 312
    assert p.title == "Morning Run"
    assert ing.device_name_of(ACTIVITY) == "Forerunner 965"


def test_multisport_parent_and_unusable_activity_are_skipped():
    assert ing.build_activity_payload({**ACTIVITY, "isParent": True}) is None
    assert ing.build_activity_payload({"userId": "x", "activityId": 1}) is None


def test_activity_type_maps_like_garmin_connect():
    assert ing.build_activity_payload({**ACTIVITY, "activityType": "ROAD_BIKING"}).workout_type == "bike"
    assert ing.build_activity_payload({**ACTIVITY, "activityType": "LAP_SWIMMING"}).workout_type == "swim"


def test_detail_samples_become_strava_shaped_streams():
    streams = ing.streams_from_samples(ACTIVITY_DETAIL["samples"])
    assert streams["time"] == [0, 1, 2]
    assert streams["heartrate"] == [120, 122, 125]
    assert streams["cadence"] == [85, 86, 87]  # steps -> strides per minute
    assert streams["distance"] == [0.0, 3.1, 6.3]
    assert streams["latlng"] == [[42.36, -71.06], [42.3601, -71.0601]]
    assert "watts" not in streams


def test_sleep_summary_maps_to_biometrics_and_stages():
    segs = ing.sleep_stage_segments(SLEEP)
    assert [s["stage"] for s in segs] == ["deep", "light", "rem", "awake"]
    bio = ing.garmin_svc._daily_biometrics_from_garmin(date(2025, 12, 29), ing.shape_sleep(SLEEP), None, None)
    assert bio.source == "garmin" and bio.external_id == "garmin:2025-12-29"
    assert bio.sleep_duration_min == 420
    assert bio.sleep_deep_pct == round(5400 / 25200 * 100, 1)
    assert bio.sleep_bedtime == datetime.fromtimestamp(T0 - 30000, tz=timezone.utc)
    assert bio.sleep_wakeup == datetime.fromtimestamp(T0 - 3600, tz=timezone.utc)
    assert bio.spo2_pct == 96.0
    naps = ing.naps_from_sleep(SLEEP)
    assert naps[0]["duration_min"] == 30


def test_daily_heart_rate_is_bucketed_to_two_minutes():
    hr = ing.heart_rates_from_daily(DAILY)
    start = DAILY["startTimeInSeconds"]
    b0 = start - start % 120
    assert hr["restingHeartRate"] == 48
    ms = [v[0] for v in hr["heartRateValues"]]
    assert ms == sorted(ms) and all(m % 120_000 == 0 for m in ms)
    assert hr["heartRateValues"][0][0] == b0 * 1000


def test_body_comp_maps_to_weigh_in_with_local_date():
    row = ing.weigh_in_from_body_comp(BODY_COMP)
    assert row["weight_kg"] == 70.3
    assert row["body_fat_pct"] == 15.2
    assert row["date"] == "2025-12-29"  # 09:20Z - 5h
    assert row["source"] == "garmin" and row["external_id"] == "official:x3a4f-bc-1"
    assert ing.weigh_in_from_body_comp({**BODY_COMP, "weightInGrams": None}) is None


# ---------------------------------------------------------------------------
# PUSH processing


def test_push_of_every_type_goes_through_existing_save_paths(stubs):
    db = _db_with_user()
    payload = {
        "activities": [ACTIVITY],
        "activityDetails": [ACTIVITY_DETAIL],
        "dailies": [DAILY],
        "sleeps": [SLEEP],
        "hrv": [HRV],
        "bodyComps": [BODY_COMP],
        "epochs": [{"userId": "g-user-1"}],
    }
    stats = _run(ing.process_notification(payload, db))
    assert stats == {"saved": 6, "skipped": 0, "failed": 0}

    # Activities: same payload, deferred TSS like the poll path, device stored for attribution.
    assert stubs.workout.await_count == 2
    wp = stubs.workout.await_args_list[0].args[0]
    assert wp.source == "garmin" and wp.garmin_activity_id == 21047282990
    assert stubs.workout.await_args_list[0].kwargs == {"skip_tss_recalc": True, "skip_daily_strain_refresh": True}
    db.table.return_value.update.assert_any_call({"via_garmin_api": True})
    db.table.return_value.update.assert_any_call({"device_name": "Forerunner 965"})
    # Metadata writes are bound to the connection generation the batch was read against.
    stubs.device_model.assert_any_call(db, "g-user-1", "Forerunner 965", connection_id=None)
    stubs.mark_push.assert_called_once_with(db, "ath-1", connection_id=None)  # once per athlete per notification
    # Only labels a row whose own source is Garmin.
    db.table.return_value.update.return_value.eq.return_value.eq.assert_any_call("source", "garmin")
    stubs.streams.assert_called_once()
    assert stubs.streams.call_args.args[1:3] == ("w-1", "ath-1")
    stubs.zones.assert_called_once()
    # Day strain for the workout day, then TSS/PMC, then one debrief on the scored workout.
    stubs.strain.assert_called_once()
    assert stubs.strain.call_args.args[1:] == ("ath-1", datetime.fromtimestamp(T0, tz=timezone.utc))
    assert stubs.order == ["pmc", "debrief"]
    assert stubs.spawned == ["post_workout_debrief"]  # the details completed it: no delay

    # Health summaries.
    stubs.hr.assert_awaited_once()
    stubs.stages.assert_called_once()
    stubs.naps.assert_called_once()
    bios = [c.args[0] for c in stubs.bio.call_args_list]
    assert {b.source for b in bios} == {"garmin"}
    assert any(b.resting_hr == 48 for b in bios)
    assert any(b.hrv_rmssd == 62 for b in bios)
    assert any(b.sleep_duration_min == 420 for b in bios)
    assert all(c.kwargs == {"skip_pmc_recalc": True, "via_garmin_api": True} for c in stubs.bio.call_args_list)
    stubs.weigh.assert_called_once()
    assert stubs.weigh.call_args.args[2][0]["weight_kg"] == 70.3

    # One PMC rebuild per athlete per notification.
    stubs.pmc.assert_awaited_once_with("ath-1", db)


def test_details_do_not_replace_stored_fit_streams(stubs):
    stubs.stored.return_value = True
    stats = _run(ing.process_notification({"activityDetails": [ACTIVITY_DETAIL]}, _db_with_user()))
    assert stats["saved"] == 1
    stubs.workout.assert_awaited_once()
    stubs.streams.assert_not_called()
    stubs.zones.assert_not_called()


def test_unique_race_on_save_is_retried_once(stubs, monkeypatch):
    monkeypatch.setattr(ing.asyncio, "sleep", AsyncMock())
    stubs.workout.side_effect = [RuntimeError("duplicate key value violates unique constraint"), "w-1"]
    stats = _run(ing.process_notification({"activities": [ACTIVITY]}, _db_with_user()))
    assert stats == {"saved": 1, "skipped": 0, "failed": 0}
    assert stubs.workout.await_count == 2


def test_unlinked_user_is_skipped(stubs):
    db = MagicMock()
    stubs.users.clear()
    stats = _run(ing.process_notification({"activities": [ACTIVITY], "dailies": [DAILY]}, db))
    assert stats == {"saved": 0, "skipped": 2, "failed": 0}
    stubs.workout.assert_not_awaited()
    stubs.pmc.assert_not_awaited()


def test_redelivered_push_is_idempotent_upserts(stubs):
    """The same summary twice goes to the same keyed upserts (no new ids)."""
    db = _db_with_user()
    _run(ing.process_notification({"activities": [ACTIVITY], "bodyComps": [BODY_COMP]}, db))
    _run(ing.process_notification({"activities": [ACTIVITY], "bodyComps": [BODY_COMP]}, db))
    a, b = (c.args[0] for c in stubs.workout.await_args_list)
    assert (a.source, a.external_id, a.garmin_activity_id) == (b.source, b.external_id, b.garmin_activity_id)
    r1, r2 = (c.args[2][0]["external_id"] for c in stubs.weigh.call_args_list)
    assert r1 == r2


def test_failing_entry_is_logged_without_health_values(stubs, caplog, monkeypatch):
    monkeypatch.setattr(ing.asyncio, "sleep", AsyncMock())
    stubs.bio.side_effect = RuntimeError("value 48 bpm rejected")
    db = _db_with_user()
    with caplog.at_level(logging.DEBUG):
        stats = _run(ing.process_notification({"hrv": [HRV], "bodyComps": [BODY_COMP]}, db))
    assert stats["failed"] == 1 and stats["saved"] == 1
    text = caplog.text
    for secret in ("62", "48 bpm", "70300", "70.3", "15.2", "tok-abc"):
        assert secret not in text
    assert "x3a4f-hrv" in text  # ids are fine


# ---------------------------------------------------------------------------
# PING processing


@pytest.fixture
def mock_http(monkeypatch):
    calls: list[httpx.Request] = []
    routes: dict[str, httpx.Response] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        for prefix, resp in routes.items():
            if str(request.url).startswith(prefix):
                return resp if resp is not None else ns.dynamic(prefix)
        return httpx.Response(404)

    real = httpx.AsyncClient

    def factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real(*a, **kw)

    monkeypatch.setattr(ing.httpx, "AsyncClient", factory)
    ns = SimpleNamespace(calls=calls, routes=routes, dynamic=None)
    return ns


def test_ping_fetches_callback_with_bearer_and_saves(stubs, mock_http):
    mock_http.routes["https://apis.garmin.com/wellness-api/rest/dailies"] = httpx.Response(200, json=[DAILY])
    db = _db_with_user()
    stats = _run(ing.process_notification(
        {"dailies": [{"userId": "g-user-1", "callbackURL": CALLBACK, "uploadStartTimeInSeconds": 1}]}, db
    ))
    assert stats["saved"] == 1
    assert len(mock_http.calls) == 1
    assert mock_http.calls[0].headers["Authorization"] == "Bearer tok-abc"
    assert str(mock_http.calls[0].url) == CALLBACK
    assert any(c.args[0].resting_hr == 48 for c in stubs.bio.call_args_list)


@pytest.mark.parametrize("url", [
    "http://apis.garmin.com/wellness-api/rest/dailies",
    "https://evil.example.com/wellness-api/rest/dailies",
    "https://apis.garmin.com.evil.example/x",
    "https://user:pw@apis.garmin.com/x",
    "https://apis.garmin.com:8443/x",
    None,
])
def test_ping_callback_off_garmin_host_is_refused(stubs, mock_http, url):
    db = _db_with_user()
    stats = _run(ing.process_notification({"sleeps": [{"userId": "g-user-1", "callbackURL": url}]}, db))
    assert stats["failed"] == 1
    assert mock_http.calls == []  # the token never left


def test_ping_callback_transient_error_is_retried(stubs, mock_http):
    responses = iter([httpx.Response(503), httpx.Response(200, json=[DAILY])])
    mock_http.routes["https://apis.garmin.com/"] = None

    def handler_override(prefix):
        return next(responses)

    mock_http.dynamic = handler_override
    stats = _run(ing.process_notification({"dailies": [{"userId": "g-user-1", "callbackURL": CALLBACK}]}, _db_with_user()))
    assert stats["saved"] == 1
    assert len(mock_http.calls) == 2


def test_ping_callback_error_is_contained(stubs, mock_http):
    mock_http.routes["https://apis.garmin.com/"] = httpx.Response(401)
    db = _db_with_user()
    stats = _run(ing.process_notification({"dailies": [{"userId": "g-user-1", "callbackURL": CALLBACK}]}, db))
    assert stats == {"saved": 0, "skipped": 0, "failed": 1}


def test_activity_file_ping_downloads_fit_and_stores_streams_and_laps(stubs, mock_http, monkeypatch):
    fit = b"\x0e\x10\x00\x00\x00\x00\x00\x00.FIT" + b"\x00" * 16
    url = "https://apis.garmin.com/wellness-api/rest/activityFile?id=21047282990&token=pull"
    mock_http.routes[url] = httpx.Response(200, content=fit)
    ts = [datetime.fromtimestamp(T0 + i, tz=timezone.utc) for i in range(3)]
    parsed = {
        "timestamps": ts, "heartrate": [120, 121, 122], "watts": [None] * 3, "cadence": [80] * 3,
        "velocity_smooth": [3.0] * 3, "altitude": [None] * 3, "distance": [0.0, 3.0, 6.0], "latlng": [],
        "laps": [{"lap_index": 0, "start_index": 0, "end_index": 2}], "sessions": [],
    }
    seen = {}

    def fake_parse(data, aid):
        seen["bytes"] = data
        return parsed

    monkeypatch.setattr(ing.garmin_svc, "_parse_fit", fake_parse)
    db = _db_with_user()
    db.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value = (
        SimpleNamespace(data=[{"id": "w-9"}])
    )
    entry = {"userId": "g-user-1", "summaryId": "21047282990", "activityId": 21047282990,
             "fileType": "FIT", "callbackURL": url, "startTimeInSeconds": T0}
    stats = _run(ing.process_notification({"activityFiles": [entry]}, db))
    assert stats["saved"] == 1
    assert seen["bytes"] == fit
    assert mock_http.calls[0].headers["Authorization"] == "Bearer tok-abc"
    assert stubs.streams.call_args.args[1] == "w-9"
    assert stubs.streams.call_args.args[3]["heartrate"] == [120, 121, 122]
    stubs.laps.assert_called_once()


def test_activity_file_before_summary_is_skipped_without_download(stubs, mock_http):
    db = _db_with_user()
    db.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value = (
        SimpleNamespace(data=[])
    )
    entry = {"userId": "g-user-1", "activityId": 5, "fileType": "FIT",
             "callbackURL": "https://apis.garmin.com/wellness-api/rest/activityFile?id=5"}
    stats = _run(ing.process_notification({"activityFiles": [entry]}, db))
    assert stats == {"saved": 0, "skipped": 1, "failed": 0}
    assert mock_http.calls == []  # the single-use URL is kept, not spent
    stubs.enqueue.assert_awaited_once_with(entry, connection_id=None)


# ---------------------------------------------------------------------------
# Backfill


def test_backfill_is_off_by_default():
    assert ing.settings.GARMIN_BACKFILL_ENABLED is False
    with pytest.raises(ing.GarminBackfillDisabled):
        _run(ing.request_backfill(MagicMock(), "ath-1", "dailies",
                                  datetime(2025, 1, 1, tzinfo=timezone.utc), datetime(2025, 2, 1, tzinfo=timezone.utc)))


def test_backfill_splits_into_one_month_windows_with_a_fresh_token(monkeypatch, mock_http):
    monkeypatch.setattr(ing.settings, "GARMIN_BACKFILL_ENABLED", True)
    mock_http.routes["https://apis.garmin.com/wellness-api/rest/backfill/sleeps"] = httpx.Response(202)
    token = AsyncMock(return_value="tok-fresh")
    monkeypatch.setattr(ing.garmin_official, "get_valid_access_token", token)
    db = MagicMock()
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    end = datetime(2025, 3, 1, tzinfo=timezone.utc)  # 59 days -> 2 windows
    statuses = _run(ing.request_backfill(db, "ath-1", "sleeps", start, end))
    assert statuses == [202, 202]
    token.assert_awaited_once_with(db, "ath-1")
    params = [dict(c.url.params) for c in mock_http.calls]
    assert params[0]["summaryStartTimeInSeconds"] == str(int(start.timestamp()))
    assert params[-1]["summaryEndTimeInSeconds"] == str(int(end.timestamp()))
    assert all(int(p["summaryEndTimeInSeconds"]) - int(p["summaryStartTimeInSeconds"]) <= 30 * 86400 for p in params)
    assert all(c.headers["Authorization"] == "Bearer tok-fresh" for c in mock_http.calls)


def test_backfill_without_an_official_connection_raises(monkeypatch):
    monkeypatch.setattr(ing.settings, "GARMIN_BACKFILL_ENABLED", True)
    monkeypatch.setattr(ing.garmin_official, "get_valid_access_token", AsyncMock(return_value=None))
    with pytest.raises(LookupError):
        _run(ing.request_backfill(MagicMock(), "ath-1", "sleeps",
                                  datetime(2025, 1, 1, tzinfo=timezone.utc), datetime(2025, 1, 2, tzinfo=timezone.utc)))


def test_backfill_rejects_unknown_type(monkeypatch):
    monkeypatch.setattr(ing.settings, "GARMIN_BACKFILL_ENABLED", True)
    with pytest.raises(ValueError):
        _run(ing.request_backfill(MagicMock(), "ath-1", "everything",
                                  datetime(2025, 1, 1, tzinfo=timezone.utc), datetime(2025, 1, 2, tzinfo=timezone.utc)))


# ---------------------------------------------------------------------------
# Webhook end to end: HMAC + dedupe still enforced, ingest runs after the 200


class _FakeRedis:
    def __init__(self):
        self.store: dict[str, str] = {}

    async def delete(self, key):
        self.store.pop(key, None)

    async def exists(self, key):
        return int(key in self.store)

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True


class _JobsTable:
    """garmin_webhook_jobs: insert (unique dedupe_key), update / delete by id, claim."""

    def __init__(self):
        self.rows: list[dict] = []
        self.fail = False

    def query(self):
        return _JobsQuery(self)


class _JobsQuery:
    def __init__(self, t: _JobsTable):
        self.t, self.op, self.payload, self.id = t, None, None, None

    def insert(self, row):
        self.op, self.payload = "insert", dict(row)
        return self

    def update(self, payload):
        self.op, self.payload = "update", dict(payload)
        return self

    def delete(self):
        self.op = "delete"
        return self

    def eq(self, col, val):
        assert col == "id"
        self.id = val
        return self

    def execute(self):
        if self.t.fail:
            raise RuntimeError("jobs table down")
        if self.op == "insert":
            key = self.payload.get("dedupe_key")
            if key and any(r.get("dedupe_key") == key for r in self.t.rows):
                raise RuntimeError('duplicate key value violates unique constraint "garmin_webhook_jobs_dedupe_key_key" (23505)')
            self.t.rows.append({"attempts": 0, **self.payload})
        elif self.op == "update":
            for r in self.t.rows:
                if r["id"] == self.id:
                    r.update(self.payload)
        elif self.op == "delete":
            self.t.rows = [r for r in self.t.rows if r["id"] != self.id]
        return SimpleNamespace(data=[])


def _db_with_jobs(athlete_id="ath-1"):
    """A MagicMock db (users come from the stubs fixture) with a real garmin_webhook_jobs."""
    db = _db_with_user(athlete_id)
    jobs_table = _JobsTable()
    plain = db.table

    def table(name):
        return jobs_table.query() if name == "garmin_webhook_jobs" else plain(name)

    db.table = MagicMock(side_effect=table)
    db.jobs = jobs_table
    return db


def test_webhook_push_end_to_end_with_dedupe(monkeypatch, stubs):
    import app.services.garmin_official_jobs as jobs

    monkeypatch.setattr(sync_router.settings, "GARMIN_WEBHOOK_PATH_TOKEN", "hook-tok")
    redis = _FakeRedis()
    monkeypatch.setattr(jobs, "get_redis", lambda: redis)
    db = _db_with_jobs()
    app.dependency_overrides[get_admin_db] = lambda: db
    body = json.dumps({"activities": [ACTIVITY], "bodyComps": [BODY_COMP]}).encode()
    try:
        client = TestClient(app)
        hdr = {"content-type": "application/json"}
        bad = client.post("/v1/sync/garmin/webhook/wrong-tok", content=body, headers=hdr)
        first = client.post("/v1/sync/garmin/webhook/hook-tok", content=body, headers=hdr)
        again = client.post("/v1/sync/garmin/webhook/hook-tok", content=body, headers=hdr)
    finally:
        app.dependency_overrides.clear()
    assert bad.status_code == 404
    assert first.status_code == 200 and again.status_code == 200
    assert stubs.workout.await_count == 1  # the duplicate body was not processed again
    stubs.weigh.assert_called_once()
    # Done: the job is gone, the body is remembered in Redis. What is left is the device
    # activity's delayed debrief (its details / file may still come).
    assert [(j["kind"], j["payload"]["workout_id"]) for j in db.jobs.rows] == [("debrief", "w-1")]
    assert list(redis.store) == [f"garmin_webhook_seen:{jobs.body_digest(body)}"]


def test_path_token_route_gates_on_the_configured_token(monkeypatch, stubs):
    monkeypatch.setattr(sync_router, "get_redis", lambda: None)
    db = _db_with_user()
    app.dependency_overrides[get_admin_db] = lambda: db
    body = json.dumps({"hrv": [HRV]}).encode()
    hdr = {"content-type": "application/json"}
    try:
        client = TestClient(app)
        monkeypatch.setattr(sync_router.settings, "GARMIN_WEBHOOK_PATH_TOKEN", None)
        unset = client.post("/v1/sync/garmin/webhook/anything", content=body, headers=hdr)
        monkeypatch.setattr(sync_router.settings, "GARMIN_WEBHOOK_PATH_TOKEN", "s3cret-path-token")
        wrong = client.post("/v1/sync/garmin/webhook/nope", content=body, headers=hdr)
        right = client.post("/v1/sync/garmin/webhook/s3cret-path-token", content=body, headers=hdr)
    finally:
        app.dependency_overrides.clear()
    assert unset.status_code == 404 and wrong.status_code == 404
    assert right.status_code == 200
    assert any(c.args[0].hrv_rmssd == 62 for c in stubs.bio.call_args_list)


# ---------------------------------------------------------------------------
# skinTemp / pulseOx (the poll read both from get_sleep_data; the Health API splits them)

SKIN_TEMP = {
    "userId": "g-user-1",
    "summaryId": "x3a4f-65f83c38",
    "calendarDate": "2025-12-29",
    "avgDeviationCelsius": -0.4,
    "durationInSeconds": 25200,
    "startTimeInSeconds": T0 - 30000,
    "startTimeOffsetInSeconds": -18000,
}

# The SLEEP window above: T0-30000 .. T0-3600 (440 min). One sample a minute across it
# (alternating 94 / 96), plus a low reading before bedtime and a 0 that must not count.
_BED, _WAKE = T0 - 30000, T0 - 3600
_POX_START = _BED - 600
_NIGHT_SAMPLES = {str(600 + 60 * i): (94 if i % 2 else 96) for i in range((_WAKE - _BED) // 60)}
PULSE_OX = {
    "userId": "g-user-1",
    "summaryId": "x3a4f-pox-1",
    "calendarDate": "2025-12-29",
    "startTimeInSeconds": _POX_START,
    "durationInSeconds": 86400,
    "startTimeOffsetInSeconds": -18000,
    "timeOffsetSpo2Values": {"0": 88, **_NIGHT_SAMPLES, "1830": 0},
    "onDemand": False,
}

_PERIOD_ROW = {
    "date": "2025-12-29",
    "started_at": datetime.fromtimestamp(_BED, tz=timezone.utc).isoformat(),
    "ended_at": datetime.fromtimestamp(_WAKE, tz=timezone.utc).isoformat(),
    "is_nap": False,
}
_NAP_ROW = {
    "date": "2025-12-29",
    "started_at": datetime.fromtimestamp(T0 + 20000, tz=timezone.utc).isoformat(),
    "ended_at": datetime.fromtimestamp(T0 + 21800, tz=timezone.utc).isoformat(),
    "is_nap": True,
}
_BIO_ROW = {"date": "2025-12-29", "spo2_pct": None, "metric_sources": {"sleep_duration_min": "garmin"}}


def _db_with_nights(periods, bios=(_BIO_ROW,)):
    db = _db_with_user()
    sel = db.table.return_value.select.return_value
    # sleep_periods: .eq(athlete).eq(source).in_(date); biometrics: .eq(athlete).in_(date)
    sel.eq.return_value.eq.return_value.in_.return_value.execute.return_value = SimpleNamespace(data=list(periods))
    sel.eq.return_value.in_.return_value.execute.return_value = SimpleNamespace(data=list(bios))
    return db


def test_skin_temp_maps_to_skin_temp_deviation_like_the_poll():
    sleep = ing.skin_temp_sleep_shape(SKIN_TEMP)
    bio = ing.garmin_svc._daily_biometrics_from_garmin(date(2025, 12, 29), sleep, None, None)
    assert bio.source == "garmin" and bio.external_id == "garmin:2025-12-29"
    assert bio.skin_temp_deviation_c == -0.4
    assert bio.skin_temp is None and bio.spo2_pct is None and bio.sleep_duration_min is None
    # 0.0 is a real "no change" reading (Garmin sends the summary only once calibrated).
    zero = ing.garmin_svc._daily_biometrics_from_garmin(
        date(2025, 12, 29), ing.skin_temp_sleep_shape({**SKIN_TEMP, "avgDeviationCelsius": 0.0}), None, None
    )
    assert zero.skin_temp_deviation_c == 0.0
    assert ing.skin_temp_sleep_shape({**SKIN_TEMP, "avgDeviationCelsius": None}) is None
    assert ing.skin_temp_sleep_shape({k: v for k, v in SKIN_TEMP.items() if k != "avgDeviationCelsius"}) is None
    assert ing.skin_temp_sleep_shape({**SKIN_TEMP, "avgDeviationCelsius": "n/a"}) is None


def test_skin_temp_push_saves_deviation(stubs):
    stats = _run(ing.process_notification({"skinTemp": [SKIN_TEMP]}, _db_with_user()))
    assert stats == {"saved": 1, "skipped": 0, "failed": 0}
    bio = stubs.bio.call_args.args[0]
    assert (bio.date, bio.source, bio.skin_temp_deviation_c) == (date(2025, 12, 29), "garmin", -0.4)
    assert stubs.bio.call_args.kwargs == {"skip_pmc_recalc": True, "via_garmin_api": True}


@pytest.mark.parametrize("body", [
    {"skinTemp": [SKIN_TEMP]}, {"dailies": [DAILY]}, {"sleeps": [SLEEP]},
    {"hrv": [{"userId": "g-user-1", "calendarDate": "2025-12-29", "lastNightAvg": 62}]},
])
def test_health_pushes_mark_biometrics_in_the_same_write(stubs, monkeypatch, body):
    # What an official disconnect purges: the marker goes in with the values
    # (process_and_save_biometrics(via_garmin_api=True)), not in a separate best-effort
    # UPDATE afterwards that could fail and leave the values unpurgeable.
    marks = []
    monkeypatch.setattr(ing, "_mark_via_api", lambda db, table, athlete_id, **m: marks.append((table, athlete_id, m)))
    _run(ing.process_notification(body, _db_with_user()))
    assert stubs.bio.call_args_list
    assert all(c.kwargs.get("via_garmin_api") is True for c in stubs.bio.call_args_list)
    assert not any(table == "biometrics" for table, _, _ in marks)


@pytest.mark.parametrize("dev", [None, 42.0])
def test_skin_temp_missing_or_implausible_is_skipped(stubs, dev):
    stats = _run(ing.process_notification({"skinTemp": [{**SKIN_TEMP, "avgDeviationCelsius": dev}]}, _db_with_user()))
    assert stats == {"saved": 0, "skipped": 1, "failed": 0}
    stubs.bio.assert_not_called()
    stubs.pmc.assert_not_awaited()


def test_pulse_ox_sleep_average_ignores_zero_and_out_of_window():
    samples = ing._spo2_samples(PULSE_OX)
    assert all(pct > 0 for _, pct in samples)
    bed = datetime.fromtimestamp(_BED, tz=timezone.utc)
    wake = datetime.fromtimestamp(_WAKE, tz=timezone.utc)
    assert ing.sleep_spo2_from_pulse_ox(samples, bed, wake) == 95.0  # not pulled down by 88 or 0
    # Too few samples in the window -> no value.
    late = datetime.fromtimestamp(_WAKE - 5 * 60, tz=timezone.utc)
    assert ing.sleep_spo2_from_pulse_ox(samples, late, wake) is None
    # Samples covering only part of the night (a summary that ends at midnight) -> no value.
    first_hour = [(ts, pct) for ts, pct in samples if ts < _BED + 3600]
    assert len(first_hour) >= ing.MIN_SLEEP_SPO2_SAMPLES
    assert ing.sleep_spo2_from_pulse_ox(first_hour, bed, wake) is None
    assert ing._spo2_samples({**PULSE_OX, "timeOffsetSpo2Values": {"0": 0, "60": None}}) == []
    assert ing._spo2_samples({**PULSE_OX, "timeOffsetSpo2Values": None}) == []


@pytest.mark.parametrize("key", ["pulseOx", "pulseox"])
def test_pulse_ox_fills_spo2_for_night_without_sleep_spo2(stubs, key):
    db = _db_with_nights([_PERIOD_ROW, _NAP_ROW])
    stats = _run(ing.process_notification({key: [PULSE_OX]}, db))
    assert stats == {"saved": 1, "skipped": 0, "failed": 0}
    bio = stubs.bio.call_args.args[0]
    assert (bio.date, bio.source, bio.external_id, bio.spo2_pct) == (
        date(2025, 12, 29), "garmin", "garmin:2025-12-29", 95.0
    )
    # Only SpO2: nothing else on the day is overwritten.
    assert bio.sleep_duration_min is None and bio.sleep_bedtime is None and bio.hrv_rmssd is None
    # Checks Garmin's own night ending on calendarDate and the next one (summary spans midnight).
    sel = db.table.return_value.select.return_value
    sel.eq.return_value.eq.assert_any_call("source", "garmin")
    sel.eq.return_value.eq.return_value.in_.assert_called_with("date", ["2025-12-29", "2025-12-30"])
    db.table.assert_any_call("sleep_periods")


@pytest.mark.parametrize("sources", [{"spo2_pct": "garmin"}, {}, None])
def test_pulse_ox_leaves_garmin_or_unattributed_spo2_alone(stubs, sources):
    bio = {**_BIO_ROW, "spo2_pct": 96.0, "metric_sources": sources}
    stats = _run(ing.process_notification({"pulseOx": [PULSE_OX]}, _db_with_nights([_PERIOD_ROW], [bio])))
    assert stats == {"saved": 0, "skipped": 1, "failed": 0}
    stubs.bio.assert_not_called()


def test_pulse_ox_over_other_provider_spo2_goes_to_source_priority(stubs):
    bio = {**_BIO_ROW, "spo2_pct": 97.0, "metric_sources": {"spo2_pct": "whoop"}}
    stats = _run(ing.process_notification({"pulseOx": [PULSE_OX]}, _db_with_nights([_PERIOD_ROW], [bio])))
    assert stats["saved"] == 1
    assert stubs.bio.call_args.args[0].spo2_pct == 95.0  # the merge decides which wins


@pytest.mark.parametrize("change", [
    {"onDemand": True},
    {"timeOffsetSpo2Values": {}},
    {"timeOffsetSpo2Values": {k: 0 for k in _NIGHT_SAMPLES}},
    {"timeOffsetSpo2Values": dict(list(_NIGHT_SAMPLES.items())[:60])},  # first hour only
    {"calendarDate": None},
])
def test_pulse_ox_spot_check_empty_zero_or_partial_is_skipped(stubs, change):
    stats = _run(ing.process_notification({"pulseOx": [{**PULSE_OX, **change}]}, _db_with_nights([_PERIOD_ROW])))
    assert stats == {"saved": 0, "skipped": 1, "failed": 0}
    stubs.bio.assert_not_called()


def test_pulse_ox_before_its_sleep_is_skipped(stubs):
    for rows in ([], [_NAP_ROW], [{**_PERIOD_ROW, "ended_at": None}]):
        stubs.bio.reset_mock()
        stats = _run(ing.process_notification({"pulseOx": [PULSE_OX]}, _db_with_nights(rows)))
        assert stats == {"saved": 0, "skipped": 1, "failed": 0}
        stubs.bio.assert_not_called()


def test_respiration_and_user_metrics_are_still_acknowledged_only(stubs):
    payload = {
        "respiration": [{"userId": "g-user-1", "summaryId": "r1", "timeOffsetEpochToBreaths": {"0": 14.6}}],
        "allDayRespiration": [{"userId": "g-user-1", "summaryId": "r2"}],
        "userMetrics": [{"userId": "g-user-1", "summaryId": "u1", "calendarDate": "2025-12-29", "vo2Max": 48.0}],
    }
    assert ing.summary_types_in(payload) == []
    assert ing.summary_types_in({**payload, "skinTemp": [SKIN_TEMP]}) == ["skinTemp"]


def test_purge_clears_new_garmin_fields():
    """skin_temp_deviation_c / spo2_pct written from skinTemp / pulseOx carry
    metric_sources='garmin', so the official purge (HEALTH_EXPORT withdrawn) removes them."""
    from app.services import garmin_official

    row = {
        "id": "b-1",
        "date": "2027-01-01",
        "via_garmin_api": True,
        "skin_temp_deviation_c": 0.4,
        "spo2_pct": 95.0,
        "hrv_rmssd": 60.0,
        "metric_sources": {"skin_temp_deviation_c": "garmin", "spo2_pct": "garmin", "hrv_rmssd": "whoop"},
        "hrv_source": "whoop",
    }
    db = MagicMock()
    chain = db.table.return_value.select.return_value.eq.return_value
    chain.order.return_value.limit.return_value.execute.return_value = SimpleNamespace(data=[row])
    garmin_official._purge_health(db, "ath-1", None)
    update = db.table.return_value.update.call_args_list[-1].args[0]
    assert update["skin_temp_deviation_c"] is None
    assert update["spo2_pct"] is None
    assert update["metric_sources"] == {"hrv_rmssd": "whoop"}
    assert "hrv_rmssd" not in update