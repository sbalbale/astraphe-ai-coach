"""Regression tests for the vendor-ingest fixes (Garmin / Intervals.icu / WHOOP / matching)."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from app.models.workout import WorkoutPayload
from app.routers import sync as sync_router
from app.services import garmin as garmin_service
from app.services import processing, whoop_backfill
from tests.test_canonical_workout_sync import _CanonicalDb


def _run(coro):
    return asyncio.run(coro)


T0 = datetime(2026, 6, 15, 21, 56, 44, tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


# --- 1. Garmin duration is elapsed time; same start + distance is the same session ---------


def test_garmin_duration_is_elapsed_time_including_pauses():
    payload = garmin_service.build_workout_payload(
        {
            "activityId": 23263035839,
            "startTimeGMT": "2026-06-15 21:56:44",
            "duration": 2334.2,  # timer time
            "elapsedDuration": 3095.0,  # pauses included, like Strava's elapsed_time
            "movingDuration": 2300.0,
            "distance": 19220.67,
            "activityType": {"typeKey": "cycling"},
        }
    )
    assert payload.duration_seconds == 3095
    assert payload.ended_at == T0 + timedelta(seconds=3095)


def test_garmin_duration_falls_back_to_timer_time():
    payload = garmin_service.build_workout_payload(
        {"activityId": 1, "startTimeGMT": "2026-06-15 21:56:44", "duration": 600.0,
         "activityType": {"typeKey": "running"}}
    )
    assert payload.duration_seconds == 600


def test_multisport_leg_carries_elapsed_duration():
    leg = garmin_service.leg_as_list_activity(
        {"activityId": 5, "summaryDTO": {"startTimeGMT": "2026-06-28 12:11:25", "duration": 300, "elapsedDuration": 339}}
    )
    assert garmin_service.build_workout_payload(leg).duration_seconds == 339


def test_same_start_and_distance_match_whatever_the_durations():
    # Strava's ride (elapsed 3095 s) is stored; Garmin's timer time (2334 s) is 25% shorter.
    db = _CanonicalDb(
        rows=[{"id": "strava-row", "athlete_id": "a", "source": "strava", "primary_source": "strava",
               "sport": "bike", "started_at": _iso(T0), "ended_at": _iso(T0 + timedelta(seconds=3095)),
               "duration_seconds": 3095, "distance_m": 19250.29, "source_ids": {"strava": ["18935640321"]}}]
    )
    row, created = processing._find_or_create_canonical_workout_sync(
        db, "a", "garmin", "bike", T0 + timedelta(seconds=20), 2334,
        external_id="23263035839", garmin_activity_id=23263035839, distance_m=19220.67,
    )
    assert created is False
    assert row["id"] == "strava-row"
    assert row["garmin_activity_id"] == 23263035839


def test_same_start_different_distance_is_not_the_same_session():
    db = _CanonicalDb(
        rows=[{"id": "r1", "athlete_id": "a", "source": "strava", "primary_source": "strava",
               "sport": "bike", "started_at": _iso(T0), "duration_seconds": 3095, "distance_m": 30000.0}]
    )
    _row, created = processing._find_or_create_canonical_workout_sync(
        db, "a", "garmin", "bike", T0, 1500, external_id="9", garmin_activity_id=9, distance_m=12000.0,
    )
    assert created is True


# --- 3. A piece inside another source's workout is marked duplicate_of -----------------------


W_START = datetime(2026, 4, 17, 10, 23, 53, tzinfo=timezone.utc)


def _whoop_hour():
    return {"id": "whoop-row", "athlete_id": "a", "source": "whoop", "primary_source": "whoop",
            "external_id": "w1", "sport": "other", "started_at": _iso(W_START),
            "ended_at": _iso(W_START + timedelta(seconds=5087)), "duration_seconds": 5087,
            "source_ids": {"whoop": "w1"}}


def test_new_piece_inside_another_sources_workout_is_marked_duplicate():
    db = _CanonicalDb(rows=[_whoop_hour()])
    start = datetime(2026, 4, 17, 10, 33, 0, tzinfo=timezone.utc)
    row, created = processing._find_or_create_canonical_workout_sync(
        db, "a", "strava", "bike", start, 2400, external_id="111", strava_activity_id=111,
    )
    assert created is True
    assert row["duplicate_of"] == "whoop-row"


def test_new_workout_holding_existing_pieces_marks_them():
    piece = {"id": "strava-piece", "athlete_id": "a", "source": "strava", "primary_source": "strava",
             "sport": "run", "started_at": "2026-04-17T11:19:30+00:00",
             "ended_at": "2026-04-17T11:39:30+00:00", "duration_seconds": 1200}
    db = _CanonicalDb(rows=[piece])
    row, created = processing._find_or_create_canonical_workout_sync(
        db, "a", "whoop", "other", W_START, 5087, external_id="w1",
    )
    assert created is True
    assert not row.get("duplicate_of")
    assert piece["duplicate_of"] == row["id"]


def test_partial_overlap_and_same_source_are_not_marked():
    db = _CanonicalDb(rows=[_whoop_hour()])
    # Starts 50 min into the hour, lasts 60 min: only ~41% inside.
    start = W_START + timedelta(minutes=50)
    row, created = processing._find_or_create_canonical_workout_sync(
        db, "a", "strava", "run", start, 3600, external_id="222", strava_activity_id=222,
    )
    assert created is True and not row.get("duplicate_of")
    # Another WHOOP session inside the WHOOP hour: same source, separate sessions.
    db2 = _CanonicalDb(rows=[_whoop_hour()])
    row2, _ = processing._find_or_create_canonical_workout_sync(
        db2, "a", "whoop", "run", W_START + timedelta(minutes=5), 600, external_id="w2",
    )
    assert not row2.get("duplicate_of")


def test_duplicate_rows_are_left_out_of_tss_and_strain_sums():
    rows = [{"id": "a", "tss": 50}, {"id": "b", "tss": 30, "duplicate_of": "a"}, {"id": "c", "tss": 10, "duplicate_of": None}]
    assert [r["id"] for r in processing.counted_workouts(rows)] == ["a", "c"]
    assert "duplicate_of" in processing.DAY_STRAIN_WORKOUT_COLUMNS


# --- 6. A provider re-sync keeps the athlete's edits ----------------------------------------


def test_resync_does_not_undo_user_edits():
    row = {"id": "w1", "source": "garmin", "primary_source": "garmin", "sport": "strength",
           "title": "Leg day", "duration_seconds": 3600, "tss": 80, "rpe": 7, "rpe_source": "user",
           "user_edited_fields": ["sport", "title", "tss"]}
    payload = WorkoutPayload(source="garmin", sport="cycling", started_at="2026-05-20T10:00:00Z",
                             duration_seconds=3700, title="Indoor Cycling", tss=55, distance_m=1000.0)
    with patch.object(processing, "find_or_create_canonical_workout", AsyncMock(return_value=(row, False))), \
         patch.object(processing, "_fetch_athlete_for_workout_sync", return_value={}), \
         patch.object(processing, "_workouts_update_by_id_sync") as write, \
         patch("app.services.anchor_history.load_history", return_value=[]), \
         patch.object(processing, "spawn_background", lambda c: c.close()):
        _run(processing.process_and_save_workout(payload, "athlete-1", MagicMock(), skip_tss_recalc=True,
                                                 skip_daily_strain_refresh=True))
    update = write.call_args.args[2]
    assert "sport" not in update and "title" not in update and "tss" not in update
    assert update["duration_seconds"] == 3700  # not edited: the provider still updates it
    assert update["distance_m"] == 1000.0


def test_lower_ranked_source_no_longer_relabels_sport():
    row = {"primary_source": "garmin", "sport": "bike"}
    out = processing._quality_filter_workout_update(row, "whoop", {"sport": "other", "title": "x"})
    assert "sport" not in out


def test_patch_records_edited_fields():
    from fastapi.testclient import TestClient

    from app.dependencies import get_current_athlete, get_user_db
    from app.main import app
    from app.routers import workouts as workouts_router

    wid = "8f0c6a0e-1d2b-4a7e-9c55-0d2a9a7b3c11"
    existing = {"id": wid, "athlete_id": "athlete-1", "source": "garmin", "sport": "bike",
                "title": "Ride", "started_at": "2026-05-20T10:00:00+00:00",
                "ended_at": "2026-05-20T11:00:00+00:00", "duration_seconds": 3600,
                "user_edited_fields": ["title"]}
    updates: list[dict] = []

    class _Q:
        def __init__(self):
            self.payload = None

        def select(self, *_a, **_k):
            return self

        def eq(self, *_a, **_k):
            return self

        def maybe_single(self):
            return self

        def update(self, payload):
            self.payload = payload
            return self

        def execute(self):
            if self.payload is not None:
                updates.append(self.payload)
                return SimpleNamespace(data=[{**existing, **self.payload}])
            return SimpleNamespace(data=dict(existing))

    db = SimpleNamespace(table=lambda _n: _Q())
    app.dependency_overrides[get_current_athlete] = lambda: "athlete-1"
    app.dependency_overrides[get_user_db] = lambda: db
    try:
        with patch.object(workouts_router, "recomputed_tss_for_edit", return_value=None), \
             patch.object(workouts_router, "recalculate_tss_history", lambda *_a, **_k: None), \
             patch.object(workouts_router, "_refresh_daily_strain_for_instant_sync", lambda *_a: None), \
             patch.object(workouts_router, "invalidate_athlete_caches", lambda *_a, **_k: None), \
             patch.object(workouts_router, "bump_body_cache_sync", lambda *_a: None):
            with TestClient(app) as client:
                res = client.patch(f"/v1/workouts/{wid}", json={"sport": "run", "rpe": 6})
    finally:
        app.dependency_overrides = {}
    assert res.status_code == 200, res.text
    edited = set(updates[0]["user_edited_fields"])
    assert {"title", "sport"} <= edited
    assert "rpe" not in edited and "rpe_source" not in edited
    assert "strain_score" in edited  # sport feeds strain: the edit's strain is kept too


# --- 2. Multisport legs get their own slice of the parent's FIT file --------------------------


def _multisport_fit():
    t0 = datetime(2026, 6, 28, 12, 11, 25, tzinfo=timezone.utc)
    ts = [t0 + timedelta(seconds=i) for i in range(30)]
    return {
        "timestamps": ts,
        "heartrate": [100 + i for i in range(30)],
        "watts": [None] * 30,
        "cadence": [None] * 30,
        "velocity_smooth": [3.0] * 30,
        "altitude": [None] * 30,
        "distance": [float(i * 10) for i in range(30)],
        "latlng": [(i, [40.0, -74.0]) for i in range(30)],
        "laps": [
            {"lap_index": 0, "start_index": 0, "end_index": 9, "elapsed_time": 10},
            {"lap_index": 1, "start_index": 10, "end_index": 14, "elapsed_time": 5},  # transition
            {"lap_index": 2, "start_index": 15, "end_index": 29, "elapsed_time": 15},
        ],
        "sessions": [
            {"start": t0, "elapsed": 9.5, "sport": "running"},
            {"start": t0 + timedelta(seconds=10), "elapsed": 4.5, "sport": "transition"},
            {"start": t0 + timedelta(seconds=15), "elapsed": 14.5, "sport": "cycling"},
        ],
    }


def test_multisport_leg_streams_are_the_legs_own_slice():
    fit = _multisport_fit()
    t0 = fit["timestamps"][0]
    run_s, run_laps = garmin_service.multisport_leg_streams(fit, t0, 10)
    bike_s, bike_laps = garmin_service.multisport_leg_streams(fit, t0 + timedelta(seconds=16), 15)

    assert run_s["heartrate"] == list(range(100, 110))
    assert run_s["time"] == list(range(10))
    assert [lap["lap_index"] for lap in run_laps] == [0] and run_laps[0]["start_index"] == 0

    assert bike_s["heartrate"] == list(range(115, 130))
    assert bike_s["time"][0] == 0
    assert bike_s["distance"][0] == 0.0 and bike_s["distance"][-1] == 140.0  # rebased
    assert len(bike_s["latlng"]) == 15
    assert len(bike_laps) == 1 and bike_laps[0]["start_index"] == 0 and bike_laps[0]["end_index"] == 14


def test_multisport_laps_written_before_records_are_indexed_by_time():
    # A Garmin multisport file writes its laps first, each with a placeholder timestamp;
    # counting records gave every lap nothing. They're placed by start + elapsed time.
    from tests.test_garmin import _FakeFitFrame

    t0 = datetime(2026, 6, 28, 12, 11, 25, tzinfo=timezone.utc)
    frames = [
        _FakeFitFrame("lap", {"start_time": t0, "timestamp": t0, "total_elapsed_time": 10.0}),
        _FakeFitFrame("lap", {"start_time": t0 + timedelta(seconds=10), "timestamp": t0, "total_elapsed_time": 10.0}),
        *[_FakeFitFrame("record", {"timestamp": t0 + timedelta(seconds=i), "heart_rate": 120 + i}) for i in range(20)],
    ]

    class _Reader:
        def __init__(self, *_a, **_k):
            pass

        def __enter__(self):
            return frames

        def __exit__(self, *_a):
            return False

    with patch.object(garmin_service.fitdecode, "FitReader", _Reader):
        parsed = garmin_service._parse_fit(b"x")
    assert [(lap["start_index"], lap["end_index"]) for lap in parsed["laps"]] == [(0, 9), (10, 19)]
    _s, second_leg_laps = garmin_service.fit_streams_and_laps(parsed, 10, 20)
    assert [(lap["start_index"], lap["end_index"]) for lap in second_leg_laps] == [(0, 9)]


def test_whole_file_is_unchanged_by_slicing_helpers():
    fit = _multisport_fit()
    streams, laps = garmin_service.fit_streams_and_laps(fit, 0, len(fit["timestamps"]))
    assert len(streams["heartrate"]) == 30 and len(laps) == 3


def test_multisport_parent_is_downloaded_once_for_all_legs(monkeypatch):
    fit = _multisport_fit()
    t0 = fit["timestamps"][0]
    downloads = []
    stored: dict[str, dict] = {}

    def _download(_client, parent_id):
        downloads.append(parent_id)
        return fit

    monkeypatch.setattr(garmin_service, "download_and_parse_fit_file", _download)
    monkeypatch.setattr(garmin_service, "download_and_parse_fit", MagicMock(side_effect=AssertionError("per-leg download")))
    monkeypatch.setattr(garmin_service, "_streams_already_stored", lambda *_a: False)
    monkeypatch.setattr(garmin_service, "_upsert_activity_streams",
                        lambda db, wid, aid, s: stored.__setitem__(wid, s) or True)
    monkeypatch.setattr(garmin_service, "_update_workout_hr_zones_from_streams", lambda *_a, **_k: None)
    monkeypatch.setattr(garmin_service, "_persist_activity_laps", lambda *_a: None)
    monkeypatch.setattr(garmin_service, "spawn_background", lambda c: c.close())
    ids = iter(["leg-run", "leg-bike"])

    async def _process(payload, *_a, **_k):
        return next(ids)

    monkeypatch.setattr(garmin_service, "process_and_save_workout", _process)
    legs = [
        {"activityId": 23408223133, "startTimeGMT": t0.strftime("%Y-%m-%d %H:%M:%S"), "elapsedDuration": 10,
         "activityType": {"typeKey": "running"}, "multisportParentId": 999},
        {"activityId": 23408223135, "startTimeGMT": (t0 + timedelta(seconds=15)).strftime("%Y-%m-%d %H:%M:%S"),
         "elapsedDuration": 15, "activityType": {"typeKey": "cycling"}, "multisportParentId": 999},
    ]
    cache: dict = {}
    with patch("app.services.coach_notifications.post_workout_debrief", MagicMock()):
        for leg in legs:
            _run(garmin_service._save_one_activity(MagicMock(), leg, "a", MagicMock(), fit_cache=cache))
    assert downloads == [999]
    assert len(stored["leg-run"]["heartrate"]) == 10
    assert len(stored["leg-bike"]["heartrate"]) == 15


# --- 7. The poll catches up from the last completed day ---------------------------------------


def test_poll_window_catches_up_from_cursor_capped_at_14_days():
    end = date(2026, 12, 9)
    assert garmin_service.poll_window(end, None) == date(2026, 12, 8)
    assert garmin_service.poll_window(end, date(2026, 12, 9)) == date(2026, 12, 8)
    assert garmin_service.poll_window(end, date(2026, 12, 3)) == date(2026, 12, 3)
    assert garmin_service.poll_window(end, date(2026, 10, 1)) == date(2026, 11, 26)


def test_poll_moves_cursor_only_after_a_completed_pass(monkeypatch):
    windows, cursor_writes = [], []
    monkeypatch.setattr(garmin_service, "_claim_sync_lock", lambda *_a: True)
    monkeypatch.setattr(garmin_service, "_release_sync_lock", lambda *_a: None)
    monkeypatch.setattr(garmin_service, "_sync_end_date", lambda *_a: date(2026, 12, 9))
    monkeypatch.setattr(garmin_service, "_read_poll_cursor", lambda *_a: date(2026, 12, 1))
    monkeypatch.setattr(garmin_service, "_write_poll_cursor", lambda db, aid, d: cursor_writes.append(d))

    async def _acts(_aid, _db, start, end, **_kw):
        windows.append((start, end))
        return {"connected": 1}

    monkeypatch.setattr(garmin_service, "sync_activities_for_athlete", _acts)
    monkeypatch.setattr(garmin_service, "sync_biometrics_for_athlete", AsyncMock(return_value=0))
    _run(garmin_service._poll_one_athlete("a", MagicMock()))
    assert windows == [(date(2026, 12, 1), date(2026, 12, 9))]
    assert cursor_writes == [date(2026, 12, 9)]

    cursor_writes.clear()
    monkeypatch.setattr(garmin_service, "sync_biometrics_for_athlete",
                        AsyncMock(side_effect=garmin_service.GarminRateLimitedError("429")))
    monkeypatch.setattr(garmin_service, "_cooldown_sync_lock", lambda *_a: None)
    _run(garmin_service._poll_one_athlete("a", MagicMock()))
    assert cursor_writes == []


# --- 8. Garmin resting HR range ---------------------------------------------------------------


def test_garmin_resting_hr_out_of_range_is_dropped():
    bio = garmin_service._daily_biometrics_from_garmin(
        date(2026, 6, 1), {"dailySleepDTO": {"sleepTimeSeconds": 25200}}, None, {"restingHeartRate": 129}
    )
    assert bio is not None and bio.resting_hr is None
    ok = garmin_service._daily_biometrics_from_garmin(date(2026, 6, 1), None, None, {"restingHeartRate": 48})
    assert ok.resting_hr == 48


# --- 9. Strava sport types --------------------------------------------------------------------


def test_strava_sport_types_map_sensibly():
    for t in ("MountainBikeRide", "GravelRide", "EBikeRide", "EMountainBikeRide", "Velomobile", "Handcycle"):
        assert processing.normalize_sport(t) == "bike", t
    assert processing.normalize_sport("Workout") == "other"
    assert processing.normalize_sport("NordicSki") == "other"
    assert processing.normalize_sport("WeightTraining") == "strength"


# --- 10. One WHOOP sport mapping ----------------------------------------------------------------


def test_webhook_and_backfill_share_the_whoop_sport_mapping():
    assert sync_router.map_whoop_sport is whoop_backfill.map_whoop_sport
    for name, sport in (("Spin", "bike"), ("indoor cycling", "bike"), ("Peloton", "bike"),
                        ("treadmill", "run"), ("erg", "row"), ("weightlifting", "strength"),
                        ("walking", "other")):
        assert whoop_backfill.map_whoop_sport(name) == sport, name
    assert whoop_backfill.map_whoop_sport(True) == "other"


def test_query_workouts_leaves_out_contained_pieces():
    from app.services import coach_workout_data as cwd

    class _Q:
        def __init__(self, rows):
            self.rows = rows
        def __getattr__(self, name):
            return lambda *a, **k: self
        def execute(self):
            from types import SimpleNamespace
            return SimpleNamespace(data=self.rows)

    class _Db:
        def table(self, name):
            return _Q([{"id": "a", "tss": 50}, {"id": "b", "tss": 15, "duplicate_of": "a"}])

    rows = cwd.query_workouts(_Db(), "ath")
    assert [r["id"] for r in rows] == ["a"]


def test_extract_fit_bytes_refuses_oversized_entries(monkeypatch):
    import io
    import zipfile

    from app.services import garmin

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("a.fit", b"x" * 2048)
    monkeypatch.setattr(garmin, "MAX_FIT_BYTES", 1024)
    assert garmin._extract_fit_bytes(buf.getvalue()) is None
    monkeypatch.setattr(garmin, "MAX_FIT_BYTES", 4096)
    assert garmin._extract_fit_bytes(buf.getvalue()) == b"x" * 2048
