"""Official Garmin ingest: parity with the garminconnect poll (power, elapsed time, laps, RPE,
multisport, off-wrist sleep, debrief timing, activity-file queue, daily PMC, weigh-in ids,
device attribution, via_garmin_api markers). Sample values are made up."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.services import garmin as garmin_svc
from app.services import garmin_official_ingest as ing
from app.services import garmin_official_jobs as jobs
from tests.test_garmin_official_ingest import (  # noqa: F401 - fixtures
    ACTIVITY,
    ACTIVITY_DETAIL,
    DAILY,
    SLEEP,
    T0,
    _db_with_user,
    _run,
    mock_http,
    stubs,
)

FILE_URL = "https://apis.garmin.com/wellness-api/rest/activityFile?id=21047282990&token=pull"
FILE_ENTRY = {"userId": "g-user-1", "summaryId": "21047282990-file", "activityId": 21047282990,
              "fileType": "FIT", "callbackURL": FILE_URL, "startTimeInSeconds": T0,
              "activityType": "ROAD_BIKING", "deviceName": "Edge 1050"}
FIT = b"\x0e\x10\x00\x00\x00\x00\x00\x00.FIT" + b"\x00" * 16


def _bike_samples(n=120, watts=200):
    return [{"startTimeInSeconds": T0 + i, "heartRate": 140, "powerInWatts": watts,
             "clockDurationInSeconds": i} for i in range(n)]


# ---------------------------------------------------------------------------
# Mapping


def test_unknown_device_is_no_device_and_marks_manual():
    assert ing.device_name_of({"deviceName": "unknown"}) is None
    assert ing.device_name_of({"deviceName": " UNKNOWN "}) is None
    assert ing.is_manual_activity({"deviceName": "Unknown"})
    assert ing.is_manual_activity({**ACTIVITY, "manual": True})
    assert not ing.is_manual_activity(ACTIVITY)


@pytest.mark.parametrize("api_type,sport", [
    ("INDOOR_RUNNING", "run"), ("RECUMBENT_CYCLING", "bike"), ("E_BIKE_FITNESS", "bike"),
    ("EBIKING", "bike"), ("E_BIKE_MOUNTAIN", "bike"), ("EMOUNTAINBIKING", "bike"),
    ("DOWNHILL_BIKING", "bike"), ("ENDURO_MTB", "bike"), ("E_ENDURO_MTB", "bike"),
    ("INDOOR_HANDCYCLING", "bike"), ("ROWING_V2", "row"), ("indoor_running", "run"),
])
def test_official_activity_types_map_like_the_poll(api_type, sport):
    assert garmin_svc.map_garmin_connect_sport(api_type) == sport
    assert ing.build_activity_payload({**ACTIVITY, "activityType": api_type}).workout_type == sport


@pytest.mark.parametrize("t", ["TRANSITION", "TRANSITION_V2", "BIKE_TO_RUN_TRANSITION_V2", "SWIM_TO_BIKE_TRANSITION"])
def test_transition_legs_are_not_workouts(t):
    assert ing.build_activity_payload({**ACTIVITY, "activityType": t}) is None


def test_power_is_forward_filled_to_one_hertz_with_normalized_power():
    # Every 2 s: each value holds until the next sample.
    samples = [{"startTimeInSeconds": T0 + 2 * i, "powerInWatts": 100 if i % 2 else 300} for i in range(60)]
    avg, norm = ing.power_from_samples(samples)
    assert avg == 201  # (30 x 300 x 2 s + 29 x 100 x 2 s + 100 x 1 s) / 119 s
    assert abs(norm - 200) <= 5  # 30 s rolling smooths the 2 s alternation away
    # Surges: normalized power above the average.
    surges = [{"startTimeInSeconds": T0 + i, "powerInWatts": 400 if (i // 60) % 2 else 100} for i in range(240)]
    avg, norm = ing.power_from_samples(surges)
    assert avg == 250 and norm > 280
    # A long pause counts 1 s, not the whole gap.
    paused = [{"startTimeInSeconds": T0, "powerInWatts": 400}, {"startTimeInSeconds": T0 + 600, "powerInWatts": 0}]
    assert ing.power_from_samples(paused)[0] == 200
    assert ing.power_from_samples(ACTIVITY_DETAIL["samples"]) is None


def test_details_carry_power_and_elapsed_time_into_the_workout(stubs):
    summary = {**ACTIVITY_DETAIL["summary"], "activityType": "ROAD_BIKING", "durationInSeconds": 100}
    detail = {**ACTIVITY_DETAIL, "summary": summary, "samples": _bike_samples(), "laps": []}
    _run(ing.process_notification({"activityDetails": [detail]}, _db_with_user()))
    p = stubs.workout.await_args.args[0]
    assert (p.average_power, p.normalized_power) == (200, 200)
    assert p.duration_seconds == 119  # clock time, not the summary's timer time
    assert p.ended_at == p.start_time + timedelta(seconds=119)


def test_detail_laps_become_activity_laps_without_a_fit_file(stubs):
    samples = [{"startTimeInSeconds": T0 + i, "heartRate": 120 + i, "totalDistanceInMeters": 3.0 * i,
                "elevationInMeters": 10.0 + (i % 3)} for i in range(10)]
    detail = {**ACTIVITY_DETAIL, "samples": samples,
              "laps": [{"startTimeInSeconds": T0}, {"startTimeInSeconds": T0 + 5}]}
    _run(ing.process_notification({"activityDetails": [detail]}, _db_with_user()))
    laps = stubs.laps.call_args.args[3]
    assert [(l["start_index"], l["end_index"]) for l in laps] == [(0, 4), (5, 9)]
    assert laps[0]["distance"] == 12.0 and laps[0]["max_heartrate"] == 124
    assert laps[1]["elapsed_time"] == 5


def test_replaced_streams_retire_the_activity_detail_cache(stubs, monkeypatch):
    import app.core.cache_invalidation as ci

    inval = AsyncMock()
    monkeypatch.setattr(ci, "invalidate_athlete_caches", inval)
    _run(ing.process_notification({"activityDetails": [ACTIVITY_DETAIL]}, _db_with_user()))
    inval.assert_any_await("ath-1", workouts=True)


def test_redelivered_summary_keeps_the_stored_elapsed_time(stubs):
    db = _db_with_user()
    db.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value = (
        SimpleNamespace(data=[{"id": "w-1", "duration_seconds": 1900}])
    )
    _run(ing.process_notification({"activities": [ACTIVITY]}, db))
    assert stubs.workout.await_args.args[0].duration_seconds == 1900


def test_trimmed_activity_in_garmin_connect_shortens_the_stored_duration(stubs):
    # manuallyUpdatedActivities: the user trimmed the activity; a shorter duration wins.
    db = _db_with_user()
    db.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value = (
        SimpleNamespace(data=[{"id": "w-1", "duration_seconds": 4500}])
    )
    _run(ing.process_notification({"manuallyUpdatedActivities": [{**ACTIVITY, "durationInSeconds": 2700}]}, db))
    assert stubs.workout.await_args.args[0].duration_seconds == 2700


# ---------------------------------------------------------------------------
# Sleep


def test_off_wrist_sleep_stores_no_stage_times():
    off = {**SLEEP, "validation": "OFF_WRIST", "sleepLevelsMap": None,
           "unmeasurableSleepDurationInSeconds": 600}
    dto = ing.shape_sleep(off)["dailySleepDTO"]
    assert dto["deepSleepSeconds"] is None and dto["remSleepSeconds"] is None and dto["awakeSleepSeconds"] is None
    assert dto["sleepTimeSeconds"] == 25200
    assert dto["sleepEndTimestampGMT"] == (SLEEP["startTimeInSeconds"] + 25200 + 600) * 1000
    bio = garmin_svc._daily_biometrics_from_garmin(date(2025, 12, 29), {"dailySleepDTO": dto}, None, None)
    assert bio.sleep_duration_min == 420 and bio.sleep_deep_pct is None and bio.sleep_awake_pct is None
    zeros = {**SLEEP, "deepSleepDurationInSeconds": 0, "lightSleepDurationInSeconds": 0,
             "remSleepInSeconds": 0, "awakeDurationInSeconds": 0}
    assert ing.shape_sleep(zeros)["dailySleepDTO"]["lightSleepSeconds"] is None
    assert ing.shape_sleep(SLEEP)["dailySleepDTO"]["deepSleepSeconds"] == 5400


# ---------------------------------------------------------------------------
# Users, markers, attribution


def test_rejected_refresh_still_stores_push_entries(stubs, monkeypatch):
    # One invalid_grant isn't proof the grant is gone (that is the refresh sweep's call):
    # push entries need no token, so they still go in.
    monkeypatch.setattr(ing.garmin_official, "get_valid_access_token",
                        AsyncMock(side_effect=ing.garmin_official.GarminTokenRevoked("gone")))
    stats = _run(ing.process_notification({"activities": [ACTIVITY]}, _db_with_user()))
    assert stats == {"saved": 1, "skipped": 0, "failed": 0}
    stubs.workout.assert_awaited_once()
    stubs.mark_push.assert_called_once()


def test_rejected_refresh_retries_pings_without_calling_garmin(stubs, monkeypatch, mock_http):
    monkeypatch.setattr(ing.garmin_official, "get_valid_access_token",
                        AsyncMock(side_effect=ing.garmin_official.GarminTokenRevoked("gone")))
    ping = {"userId": "g-user-1", "callbackURL": "https://apis.garmin.com/wellness-api/rest/dailies?token=x"}
    failed: dict = {}
    stats = _run(ing.process_notification({"dailies": [ping], "activities": [ACTIVITY]}, _db_with_user(), failed=failed))
    assert stats == {"saved": 1, "skipped": 0, "failed": 1}
    assert failed == {"dailies": [ping]}  # the webhook job retries it
    assert mock_http.calls == []  # never fetched without a bearer token


def test_rejected_refresh_keeps_activity_files_for_a_retry(stubs, monkeypatch, mock_http):
    monkeypatch.setattr(ing.garmin_official, "get_valid_access_token",
                        AsyncMock(side_effect=ing.garmin_official.GarminTokenRevoked("gone")))
    db = _db_with_user()
    db.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value = (
        SimpleNamespace(data=[{"id": "w-9"}])
    )
    stats = _run(ing.process_notification({"activityFiles": [FILE_ENTRY]}, db))
    assert stats == {"saved": 0, "skipped": 1, "failed": 0}
    assert mock_http.calls == []  # the single-use URL isn't spent on a refused request
    stubs.enqueue.assert_awaited_once_with(FILE_ENTRY, connection_id=None)


def test_health_rows_are_marked_as_official(stubs):
    db = _db_with_user()
    _run(ing.process_notification({"dailies": [DAILY], "sleeps": [SLEEP]}, db))
    tables = [c.args[0] for c in db.table.call_args_list]
    for t in ("heart_rate_series", "sleep_stage_segments", "sleep_periods"):
        assert t in tables
    # biometrics: marked in the same write as the values
    assert all(c.kwargs.get("via_garmin_api") is True for c in stubs.bio.call_args_list)
    db.table.return_value.update.assert_any_call({"via_garmin_api": True})
    assert ing.weigh_in_from_body_comp({"measurementTimeInSeconds": T0, "weightInGrams": 70000})["via_garmin_api"]


def test_daily_with_only_heart_rate_bumps_the_body_cache(stubs, monkeypatch):
    import app.core.body_cache as body_cache

    bump = AsyncMock()
    monkeypatch.setattr(body_cache, "bump_body_cache", bump)
    daily = {**DAILY, "restingHeartRateInBeatsPerMinute": None}
    _run(ing.process_notification({"dailies": [daily]}, _db_with_user()))
    bump.assert_awaited_once_with("ath-1")


# ---------------------------------------------------------------------------
# Debrief timing


def test_device_activity_summary_alone_debriefs_after_a_delay(stubs):
    """The delayed debrief is a durable job (survives a restart), not an in-process timer."""
    from tests.test_garmin_official_ingest import _db_with_jobs

    db = _db_with_jobs()
    _run(ing.process_notification({"activities": [ACTIVITY]}, db))
    assert stubs.spawned == []
    [job] = db.jobs.rows
    assert job["kind"] == "debrief" and job["payload"]["workout_id"] == "w-1"
    assert job["payload"]["athlete_id"] == "ath-1"
    due = datetime.fromisoformat(job["next_attempt_at"]) - datetime.now(timezone.utc)
    assert 100 < due.total_seconds() <= 120


def test_delayed_debrief_falls_back_to_a_timer_when_the_queue_is_down(stubs):
    from tests.test_garmin_official_ingest import _db_with_jobs

    db = _db_with_jobs()
    db.jobs.fail = True
    _run(ing.process_notification({"activities": [ACTIVITY]}, db))
    assert stubs.spawned == ["_debrief_after_delay"]


def test_manual_activity_debriefs_right_away(stubs):
    _run(ing.process_notification({"activities": [{**ACTIVITY, "manual": True, "deviceName": "unknown"}]}, _db_with_user()))
    assert stubs.spawned == ["post_workout_debrief"]
    stubs.device_model.assert_not_called()


def test_delayed_debrief_waits_then_claims(monkeypatch):
    import app.services.coach_notifications as cn

    sleep, debrief = AsyncMock(), AsyncMock()
    monkeypatch.setattr(ing.asyncio, "sleep", sleep)
    monkeypatch.setattr(cn, "post_workout_debrief", debrief)
    _run(ing._debrief_after_delay("db", "ath-1", "w-1"))
    sleep.assert_awaited_once_with(ing.DEBRIEF_FALLBACK_DELAY_S)
    debrief.assert_awaited_once_with("db", "ath-1", "w-1")


# ---------------------------------------------------------------------------
# Activity files


def _stored(db, row):
    db.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value = (
        SimpleNamespace(data=[row])
    )


def _parsed(sessions=(), n=3, start=T0):
    ts = [datetime.fromtimestamp(start + i, tz=timezone.utc) for i in range(n)]
    return {
        "timestamps": ts, "heartrate": [130] * n, "watts": [210] * n, "cadence": [90] * n,
        "velocity_smooth": [8.0] * n, "altitude": [None] * n, "distance": [8.0 * i for i in range(n)],
        "latlng": [], "laps": [{"lap_index": 0, "start_index": 0, "end_index": n - 1}], "sessions": list(sessions),
    }


def test_fit_file_refreshes_strain_and_rescores_with_power_and_rpe(stubs, mock_http, monkeypatch):
    mock_http.routes[FILE_URL] = httpx.Response(200, content=FIT)
    session = {"start": datetime.fromtimestamp(T0, tz=timezone.utc), "elapsed": 2000.0, "sport": "cycling",
               "avg_power": 205, "norm_power": 221, "workout_rpe": 70}
    monkeypatch.setattr(ing.garmin_svc, "_parse_fit", lambda data, aid: _parsed([session]))
    db = _db_with_user()
    _stored(db, {"id": "w-9", "started_at": "2025-12-29T09:20:00+00:00", "duration_seconds": 1800, "sport": "bike"})
    db.table.return_value.select.return_value.eq.return_value.maybe_single.return_value.execute.return_value = SimpleNamespace(
        data={"id": "w-9", "source": "garmin", "sport": "bike", "started_at": "2025-12-29T09:20:00+00:00",
              "duration_seconds": 1800, "avg_power_w": None, "norm_power_w": None, "hr_zone_2_pct": 60, "rpe": None}
    )
    stats = _run(ing.process_notification({"activityFiles": [FILE_ENTRY]}, db))
    assert stats["saved"] == 1
    # C: the FIT-only notification refreshes day strain and the PMC too.
    stubs.strain.assert_called_once()
    stubs.pmc.assert_awaited_once()
    # Zones with the elapsed time; then the workout re-scored with power, elapsed time, RPE.
    assert stubs.zones.call_args.args[4] == 2000
    p = stubs.workout.await_args.args[0]
    assert (p.source, p.garmin_activity_id, p.external_id) == ("garmin", 21047282990, "21047282990")
    assert (p.average_power, p.normalized_power, p.duration_seconds) == (205, 221, 2000)
    assert (p.rpe, p.rpe_source) == (7.0, "vendor")
    assert p.hr_zone_2_pct == 60  # the stored zones stay
    assert stubs.spawned == ["post_workout_debrief"]


def test_multisport_leg_gets_only_its_slice_of_the_file(stubs, mock_http, monkeypatch):
    mock_http.routes[FILE_URL] = httpx.Response(200, content=FIT)
    t = lambda s: datetime.fromtimestamp(T0 + s, tz=timezone.utc)  # noqa: E731
    sessions = [
        {"start": t(0), "elapsed": 10, "sport": "swimming"},
        {"start": t(10), "elapsed": 5, "sport": "transition"},
        {"start": t(15), "elapsed": 15, "sport": "cycling"},
    ]
    monkeypatch.setattr(ing.garmin_svc, "_parse_fit", lambda data, aid: _parsed(sessions, n=30))
    db = _db_with_user()
    _stored(db, {"id": "w-leg", "started_at": t(15).isoformat(), "duration_seconds": 15, "sport": "bike"})
    _run(ing.process_notification({"activityFiles": [{**FILE_ENTRY, "activityType": "CYCLING"}]}, db))
    streams = stubs.streams.call_args.args[3]
    assert streams["time"][0] == 0 and len(streams["time"]) == 15


@pytest.mark.parametrize("entry", [
    {**FILE_ENTRY, "activityType": "MULTI_SPORT"},
    {**FILE_ENTRY, "activityType": "TRANSITION_V2"},
    {**FILE_ENTRY, "fileType": "PDF"},
])
def test_files_that_belong_to_no_workout_are_dropped(stubs, mock_http, entry):
    stats = _run(ing.process_notification({"activityFiles": [entry]}, _db_with_user()))
    assert stats["skipped"] == 1 and mock_http.calls == []
    stubs.enqueue.assert_not_awaited()


@pytest.mark.parametrize("status,kept", [(410, False), (503, True), (401, True)])
def test_file_download_failures(stubs, mock_http, monkeypatch, status, kept):
    mock_http.routes[FILE_URL] = httpx.Response(status)
    db = _db_with_user()
    _stored(db, {"id": "w-9", "started_at": "2025-12-29T09:20:00+00:00", "duration_seconds": 1800, "sport": "bike"})
    stats = _run(ing.process_notification({"activityFiles": [FILE_ENTRY]}, db))
    assert stats == {"saved": 0, "skipped": 1, "failed": 0}
    assert stubs.enqueue.await_count == (1 if kept else 0)


def test_no_download_slot_keeps_the_file(stubs, mock_http, monkeypatch):
    monkeypatch.setattr(jobs, "acquire_file_download_slot", AsyncMock(return_value=False))
    db = _db_with_user()
    _stored(db, {"id": "w-9", "started_at": "2025-12-29T09:20:00+00:00"})
    _run(ing.process_notification({"activityFiles": [FILE_ENTRY]}, db))
    assert mock_http.calls == []
    stubs.enqueue.assert_awaited_once()


def test_tcx_file_is_parsed_into_streams_and_laps():
    tcx = b"""<?xml version="1.0"?>
<TrainingCenterDatabase xmlns="http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2">
 <Activities><Activity Sport="Running"><Id>2025-12-29T09:20:00Z</Id>
  <Lap StartTime="2025-12-29T09:20:00Z"><TotalTimeSeconds>2</TotalTimeSeconds><DistanceMeters>6</DistanceMeters>
   <Track>
    <Trackpoint><Time>2025-12-29T09:20:00Z</Time><Position><LatitudeDegrees>42.1</LatitudeDegrees><LongitudeDegrees>-71.1</LongitudeDegrees></Position>
     <DistanceMeters>0</DistanceMeters><HeartRateBpm><Value>120</Value></HeartRateBpm></Trackpoint>
    <Trackpoint><Time>2025-12-29T09:20:02Z</Time><DistanceMeters>6</DistanceMeters><HeartRateBpm><Value>124</Value></HeartRateBpm></Trackpoint>
   </Track></Lap>
 </Activity></Activities></TrainingCenterDatabase>"""
    parsed = ing.parse_tcx(tcx)
    streams, laps = garmin_svc.fit_streams_and_laps(parsed, 0, len(parsed["timestamps"]))
    assert streams["time"] == [0, 2] and streams["heartrate"] == [120, 124]
    assert streams["latlng"] == [[42.1, -71.1]]
    assert laps[0]["distance"] == 6.0 and (laps[0]["start_index"], laps[0]["end_index"]) == (0, 1)
    assert ing.parse_tcx(b"<!DOCTYPE x [<!ENTITY a 'b'>]><x>&a;</x>") is None


def test_retry_of_a_kept_file_finishes_the_athlete(stubs, mock_http, monkeypatch):
    mock_http.routes[FILE_URL] = httpx.Response(200, content=FIT)
    monkeypatch.setattr(ing.garmin_svc, "_parse_fit", lambda data, aid: _parsed())
    db = _db_with_user()
    _stored(db, {"id": "w-9", "started_at": "2025-12-29T09:20:00+00:00", "duration_seconds": 3, "sport": "bike"})
    assert _run(ing.retry_activity_file(db, FILE_ENTRY)) == ing.FILE_SAVED
    stubs.pmc.assert_awaited_once()
    stubs.users.clear()
    assert _run(ing.retry_activity_file(db, FILE_ENTRY)) == ing.FILE_DROPPED


# ---------------------------------------------------------------------------
# Jobs: download budget, kept files, daily PMC (in-process: no Redis in tests)


@pytest.fixture
def no_redis(monkeypatch):
    monkeypatch.setattr(jobs, "get_redis", lambda: None)
    jobs._local_queue.clear()
    jobs._local_downloads.clear()
    yield
    jobs._local_queue.clear()
    jobs._local_downloads.clear()


def test_download_budget_is_per_minute(no_redis, monkeypatch):
    monkeypatch.setattr(jobs, "FILE_DOWNLOADS_PER_MINUTE", 2)
    assert _run(jobs.acquire_file_download_slot())
    assert _run(jobs.acquire_file_download_slot())
    assert not _run(jobs.acquire_file_download_slot(max_wait_s=0))


class _FakeRedis:
    def __init__(self):
        self.kv, self.z, self.h = {}, {}, {}

    async def incr(self, k):
        self.kv[k] = int(self.kv.get(k, 0)) + 1
        return self.kv[k]

    async def expire(self, k, s):
        return True

    async def hset(self, name, k, v):
        self.h[k] = v

    async def hget(self, name, k):
        return self.h.get(k)

    async def hdel(self, name, k):
        self.h.pop(k, None)

    async def zadd(self, name, mapping):
        self.z.update(mapping)

    async def zrangebyscore(self, name, lo, hi, start=0, num=None):
        return [k for k, v in sorted(self.z.items(), key=lambda kv: kv[1]) if lo <= v <= hi][:num]

    async def zrem(self, name, k):
        return 1 if self.z.pop(k, None) is not None else 0

    async def zscore(self, name, k):
        return self.z.get(k)

    async def delete(self, *keys):
        return sum(1 for k in keys if self.kv.pop(k, None) is not None)

    async def set(self, k, v, nx=False, ex=None):
        if nx and k in self.kv:
            return None
        self.kv[k] = v
        return True


def test_budget_and_queue_are_shared_through_redis(monkeypatch):
    r = _FakeRedis()
    monkeypatch.setattr(jobs, "get_redis", lambda: r)
    monkeypatch.setattr(jobs, "FILE_DOWNLOADS_PER_MINUTE", 1)
    assert _run(jobs.acquire_file_download_slot())
    assert not _run(jobs.acquire_file_download_slot(max_wait_s=0))
    assert _run(jobs.enqueue_activity_file(FILE_ENTRY))
    assert list(r.z) == ["21047282990-file"]
    items = _run(jobs._take_due(jobs.time.time() + 3600))
    assert items[0]["entry"] == FILE_ENTRY and items[0]["attempts"] == 1
    assert list(r.h) == ["21047282990-file"]  # leased, not removed
    assert _run(jobs._claim_pmc_hour()) and not _run(jobs._claim_pmc_hour())


def _redis_queue(monkeypatch):
    r = _FakeRedis()
    monkeypatch.setattr(jobs, "get_redis", lambda: r)
    jobs._local_queue.clear()
    return r


def test_kept_file_survives_a_restart_mid_retry(monkeypatch):
    # The replica claims the file and dies before the retry finishes: the entry is still in
    # Redis and comes due again once the lease runs out.
    r = _redis_queue(monkeypatch)
    now = jobs.time.time()
    assert _run(jobs.enqueue_activity_file(FILE_ENTRY, first_seen=now))
    due = now + 3600
    [item] = _run(jobs._take_due(due))  # ... and the process is killed here
    assert item["entry"] == FILE_ENTRY
    assert _run(jobs._take_due(due + 1)) == []  # another replica: leased, not its turn
    r.kv.clear()  # the claim key expires with the lease
    [again] = _run(jobs._take_due(due + jobs.FILE_CLAIM_LEASE_S + 1))
    assert again["entry"] == FILE_ENTRY and again["attempts"] == item["attempts"]


def test_claimed_file_is_deleted_only_on_a_final_outcome(monkeypatch):
    r = _redis_queue(monkeypatch)
    now = jobs.time.time()
    monkeypatch.setattr(jobs.time, "time", lambda: now + 3600)
    assert _run(jobs.enqueue_activity_file(FILE_ENTRY, first_seen=now + 3590))
    # Still waiting for its activity: rescheduled, claim released.
    monkeypatch.setattr(ing, "retry_activity_file", AsyncMock(return_value=ing.FILE_WAIT))
    monkeypatch.setattr(jobs.time, "time", lambda: now + 3700)
    assert _run(jobs.activity_file_retry_tick(MagicMock())) == 1
    assert list(r.h) == ["21047282990-file"] and json.loads(r.h["21047282990-file"])["attempts"] == 2
    assert r.z["21047282990-file"] < now + 3700 + jobs.FILE_CLAIM_LEASE_S  # the retry delay, not the lease
    assert not any(k.startswith("garmin:actfile:claim:") for k in r.kv)
    # Saved: gone.
    monkeypatch.setattr(ing, "retry_activity_file", AsyncMock(return_value=ing.FILE_SAVED))
    monkeypatch.setattr(jobs.time, "time", lambda: now + 7200)
    assert _run(jobs.activity_file_retry_tick(MagicMock())) == 1
    assert r.z == {} and r.h == {}
    assert not any(k.startswith("garmin:actfile:claim:") for k in r.kv)


def test_claimed_file_past_its_url_lifetime_is_deleted(monkeypatch):
    r = _redis_queue(monkeypatch)
    now = jobs.time.time()
    first_seen = now - jobs.FILE_CALLBACK_TTL_S + 60
    _run(jobs.enqueue_activity_file(FILE_ENTRY, first_seen=now))
    r.h["21047282990-file"] = json.dumps({"entry": FILE_ENTRY, "first_seen": first_seen, "attempts": 5})
    r.z["21047282990-file"] = now - 1
    monkeypatch.setattr(ing, "retry_activity_file", AsyncMock(return_value=ing.FILE_RETRY))
    assert _run(jobs.activity_file_retry_tick(MagicMock())) == 1
    assert r.z == {} and r.h == {}


def test_a_file_settled_by_another_replica_is_not_claimed_again(monkeypatch):
    r = _redis_queue(monkeypatch)
    now = jobs.time.time()
    _run(jobs.enqueue_activity_file(FILE_ENTRY, first_seen=now))
    r.z["21047282990-file"] = now + 500  # rescheduled by the replica that just retried it
    real_range = r.zrangebyscore

    async def stale_range(*a, **k):  # this replica read the due list before that
        return ["21047282990-file"]

    r.zrangebyscore = stale_range
    assert _run(jobs._take_due(now)) == []
    r.zrangebyscore = real_range
    assert not any(k.startswith("garmin:actfile:claim:") for k in r.kv)


def test_kept_file_is_retried_until_its_url_expires(no_redis, monkeypatch):
    now = jobs.time.time()
    assert _run(jobs.enqueue_activity_file(FILE_ENTRY, first_seen=now))
    assert _run(jobs._take_due(now)) == []  # not due yet
    # Due: a retry that still can't store it keeps it for the next try.
    monkeypatch.setattr(ing, "retry_activity_file", AsyncMock(return_value=ing.FILE_WAIT))
    monkeypatch.setattr(jobs.time, "time", lambda: now + 30)
    assert _run(jobs.activity_file_retry_tick(MagicMock())) == 1
    (due, item), = jobs._local_queue.values()
    assert item["attempts"] == 2 and due > now + 30
    # Saved: gone from the queue.
    monkeypatch.setattr(jobs.time, "time", lambda: now + 200)
    monkeypatch.setattr(ing, "retry_activity_file", AsyncMock(return_value=ing.FILE_SAVED))
    assert _run(jobs.activity_file_retry_tick(MagicMock())) == 1
    assert jobs._local_queue == {}
    # Past the callback URL's lifetime: dropped.
    assert not _run(jobs.enqueue_activity_file(FILE_ENTRY, first_seen=now - jobs.FILE_CALLBACK_TTL_S, attempts=3))


def test_daily_pmc_rebuilds_official_athletes_behind_today(monkeypatch):
    db = MagicMock()
    db.table.return_value.select.return_value.eq.return_value.eq.return_value.execute.return_value = SimpleNamespace(
        data=[{"athlete_id": "a1"}, {"athlete_id": "a2"}]
    )
    monkeypatch.setattr(garmin_svc, "_athlete_offset_min", lambda db, a: -300)
    monkeypatch.setattr(garmin_svc, "_pmc_behind_local_today", lambda db, a, off: a == "a1")
    import app.services.processing as processing

    rebuild = MagicMock()
    monkeypatch.setattr(processing, "recalculate_tss_history", rebuild)
    assert _run(jobs.pmc_daily_tick(db)) == 1
    rebuild.assert_called_once_with("a1", db)
    db.table.return_value.select.return_value.eq.return_value.eq.assert_called_with("auth_method", "oauth2")


# ---------------------------------------------------------------------------
# Weigh-ins: one row while the poll and the official API both deliver


def test_official_weigh_in_reuses_the_polled_row_id():
    from app.services import weight

    db = MagicMock()
    db.table.return_value.select.return_value.eq.return_value.eq.return_value.gte.return_value.lte.return_value.execute.return_value = (
        SimpleNamespace(data=[{"external_id": "1735000000123", "measured_at": "2025-12-29T09:20:00+00:00"},
                              {"external_id": "daily:2025-12-29", "measured_at": "2025-12-29T09:20:00+00:00"}])
    )
    row = ing.weigh_in_from_body_comp({"summaryId": "bc-1", "measurementTimeInSeconds": T0, "weightInGrams": 70300})
    out = weight._reuse_stored_garmin_ids(db, "ath-1", [row])
    assert out[0]["external_id"] == "1735000000123" and out[0]["via_garmin_api"] is True
    # Already stored under its own id: unchanged.
    db.table.return_value.select.return_value.eq.return_value.eq.return_value.gte.return_value.lte.return_value.execute.return_value = (
        SimpleNamespace(data=[{"external_id": "official:bc-1", "measured_at": "2025-12-29T09:20:00+00:00"},
                              {"external_id": "1735000000123", "measured_at": "2025-12-29T09:20:00+00:00"}])
    )
    assert weight._reuse_stored_garmin_ids(db, "ath-1", [row])[0]["external_id"] == "official:bc-1"
    # A different instant is a different weigh-in.
    later = {**row, "measured_at": "2025-12-29T10:20:00+00:00"}
    assert weight._reuse_stored_garmin_ids(db, "ath-1", [later])[0]["external_id"] == "official:bc-1"


# ---------------------------------------------------------------------------
# Workout list: device attribution


def test_workout_list_exposes_device_name_and_hides_unknown(monkeypatch):
    from fastapi.testclient import TestClient

    from app.dependencies import get_current_athlete, get_user_db
    from app.main import app
    from app.routers import workouts as workouts_router

    assert "device_name" in workouts_router._WORKOUT_LIST_COLUMNS
    db = MagicMock()
    rows = [
        {"id": "1", "source": "garmin", "started_at": "2025-12-29T09:20:00+00:00", "device_name": "Forerunner 965"},
        {"id": "2", "source": "garmin", "started_at": "2025-12-28T09:20:00+00:00", "device_name": "unknown"},
        {"id": "3", "source": "strava", "started_at": "2025-12-27T09:20:00+00:00", "device_name": None},
    ]
    db.table.return_value.select.return_value.eq.return_value.order.return_value.limit.return_value.execute.return_value = (
        SimpleNamespace(data=rows)
    )
    monkeypatch.setattr(workouts_router, "get_cached_sync", lambda *a: None)
    monkeypatch.setattr(workouts_router, "set_cached_sync", lambda *a: None)
    app.dependency_overrides[get_current_athlete] = lambda: "ath-1"
    app.dependency_overrides[get_user_db] = lambda: db
    try:
        res = TestClient(app).get("/v1/workouts?limit=5")
    finally:
        app.dependency_overrides.clear()
    assert [w["device_name"] for w in res.json()] == ["Forerunner 965", None, None]


def test_session_rpe_is_read_on_the_cr10_scale():
    assert ing._session_rpe({"workout_rpe": 70}) == 7.0
    assert ing._session_rpe({"workout_rpe": 0}) is None
    assert ing._session_rpe(None) is None


def test_official_jobs_loop_starts_only_with_the_official_api_configured(monkeypatch):
    from app import main

    spawned = []
    monkeypatch.setattr(main, "_spawn", lambda coro, loop=False: (spawned.append(coro.cr_code.co_name), coro.close()))
    monkeypatch.setattr(main.settings, "BACKGROUND_LOOPS_ENABLED", True)
    monkeypatch.setattr(ing.garmin_official, "is_configured", lambda: False)
    _run(main.start_garmin_official_jobs_loop())
    assert spawned == []
    monkeypatch.setattr(ing.garmin_official, "is_configured", lambda: True)
    _run(main.start_garmin_official_jobs_loop())
    assert spawned == ["official_jobs_loop"]


def test_marker_goes_on_a_merged_row_but_the_device_label_does_not():
    from tests.test_garmin_official import FakeDB

    db = FakeDB(workouts=[{"id": "w-s", "source": "strava"}, {"id": "w-g", "source": "garmin"}])
    ing._mark_workout(db, "w-s", "Edge 540")
    ing._mark_workout(db, "w-g", "Edge 540")
    rows = {w["id"]: w for w in db.tables["workouts"]}
    assert rows["w-s"]["via_garmin_api"] is True and "device_name" not in rows["w-s"]
    assert rows["w-g"]["via_garmin_api"] is True and rows["w-g"]["device_name"] == "Edge 540"


def test_last_push_only_moves_when_something_was_stored(stubs):
    # Every entry fails to save: the connection must not look freshly synced.
    stubs.workout.side_effect = RuntimeError("db down")
    stats = _run(ing.process_notification({"activities": [ACTIVITY]}, _db_with_user()))
    assert stats["failed"] == 1
    stubs.mark_push.assert_not_called()
