"""Strain = cardiovascular + neuromuscular load; session RPE from the app, Strava, Garmin, coach."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.dependencies import get_current_athlete, get_user_db
from app.main import app
from app.models.workout import WorkoutPayload, WorkoutUpdatePayload
from app.routers import workouts as workouts_router
from app.services import algorithms as alg
from app.services import processing
from app.services.coach_workout_data import parse_coach_rpe
from app.services.garmin import build_workout_payload
from app.services.strava import _workout_payload_from_strava
from tests.test_process_and_save_workout import _base_payload, _patch_common, _run_async


# --- Model ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sport,weight",
    [("strength", 0.60), ("run", 0.35), ("row", 0.30), ("bike", 0.15), ("swim", 0.08), ("mobility", 0.05), ("other", 0.10)],
)
def test_neuromuscular_load_is_minutes_x_rpe_x_sport_weight(sport, weight):
    assert alg.neuromuscular_load(sport, 60, rpe=7) == pytest.approx(60 * 0.7 * weight)


def test_unknown_sport_uses_the_other_weight():
    assert alg.neuromuscular_load("curling", 60, rpe=5) == pytest.approx(60 * 0.5 * 0.10)


def test_rpe_defaults_when_none_logged():
    # Strength / mobility: their defaults, even with zones (heart rate says little about a lift).
    assert alg.neuromuscular_load("strength", 60, zone_pcts={5: 100}) == pytest.approx(60 * 0.6 * 0.60)
    assert alg.neuromuscular_load("mobility", 60) == pytest.approx(60 * 0.3 * 0.05)
    # Endurance without zones: 4.
    assert alg.neuromuscular_load("run", 60) == pytest.approx(60 * 0.4 * 0.35)


def test_rpe_estimated_from_the_zone_mix():
    assert alg.estimated_rpe_from_zones({1: 100}) == 2
    assert alg.estimated_rpe_from_zones({2: 50, 4: 50}) == pytest.approx(5.0)
    assert alg.estimated_rpe_from_zones({5: 100, 1: None}) == 9
    assert alg.estimated_rpe_from_zones({}) is None
    assert alg.estimated_rpe_from_zones({1: 0, 2: 0}) is None
    assert alg.neuromuscular_load("run", 60, zone_pcts={2: 100}) == pytest.approx(60 * 0.3 * 0.35)


def test_logged_rpe_beats_the_estimate():
    assert alg.neuromuscular_load("run", 60, rpe=8, zone_pcts={2: 100}) == pytest.approx(60 * 0.8 * 0.35)


def test_zero_minutes_is_zero_load():
    assert alg.neuromuscular_load("strength", 0, rpe=10) == 0


def test_cardiovascular_load_has_no_sport_factor():
    assert alg.cardiovascular_load({1: 60, 3: 10}) == pytest.approx(60 * 0.5 + 10 * 2.5)


def test_strain_from_loads_is_the_saturating_curve():
    assert alg.strain_from_loads(0, 0) == 0
    assert alg.strain_from_loads(100, 50) == round(100 * (1 - math.exp(-150 / 150)))
    assert alg.strain_from_loads(10_000, 0) == 100


def test_calibration_60_min_rpe6_lift_matches_the_old_multiplier_score():
    old = round(100 * (1 - math.exp(-(60 * 0.5 * 1.7) / 150)))  # Z1-only, x1.7
    new = alg.workout_strain_fields("strength", 3600, {1: 100}, rpe=6)["strain_score"]
    assert abs(new - old) <= 2


def test_calibration_targets_for_endurance():
    def added(sport, zones, rpe=None):
        f = alg.workout_strain_fields(sport, 3600, zones, rpe)
        return f["strain_score"] - alg.strain_from_loads(f["strain_load_cv"], 0)

    assert 1 <= added("run", {2: 100}) <= 4  # easy hour run adds ~2-3
    assert 4 <= added("row", {2: 100}, rpe=7) <= 8  # an hour's row at RPE 7 adds ~5-6
    # On top of an already hard session the curve saturates, so the same load adds less.
    assert added("row", {3: 50, 4: 50}, rpe=7) < added("row", {2: 100}, rpe=7)
    assert added("swim", {2: 100}) <= 2  # a swim adds ~1


def test_workout_strain_fields_without_zones_has_only_the_muscular_part():
    f = alg.workout_strain_fields("strength", 2700, None, rpe=8)
    assert f["strain_load_cv"] == 0
    assert f["strain_load_nm"] == round(45 * 0.8 * 0.6, 2)
    assert f["strain_score"] == alg.strain_from_loads(0, 45 * 0.8 * 0.6) > 0


def test_tss_is_unchanged_by_rpe():
    athlete = {"max_hr": 190, "resting_hr": 50, "threshold_hr": 165, "threshold_hr_source": "manual"}
    out = {}
    for rpe in (None, 3, 9):
        p = _base_payload(sport="run", hr_zone_2_pct=60, hr_zone_3_pct=40, rpe=rpe)
        p1, p2, p3 = _patch_common(athlete=athlete, created=True)
        with p1, p2, p3 as upd:
            _run_async(processing.process_and_save_workout(p, "a", _NoAnchorsDb(), skip_tss_recalc=True, skip_daily_strain_refresh=True))
        out[rpe] = upd.call_args[0][2]
    assert out[None]["tss"] == out[3]["tss"] == out[9]["tss"] > 0
    assert out[9]["strain_score"] > out[3]["strain_score"]


class _NoAnchorsDb:
    """Enough of a client for load_history (anchor history) to find nothing."""

    def table(self, _name):
        return self

    def __getattr__(self, _name):
        return lambda *a, **k: self

    def execute(self):
        return SimpleNamespace(data=[])


# --- RPE sources: re-sync, Strava, Garmin, coach ---------------------------------------------------


def _resync(row, **payload_kw):
    payload = _base_payload(**payload_kw)
    p1, p2, p3 = _patch_common(row=row)
    with p1, p2, p3 as upd:
        _run_async(processing.process_and_save_workout(payload, "a", _NoAnchorsDb(), skip_tss_recalc=True, skip_daily_strain_refresh=True))
    return upd.call_args[0][2]


def test_a_user_rpe_survives_a_vendor_resync_and_still_drives_strain():
    row = {"id": "w1", "source": "strava", "primary_source": "strava", "rpe": 9, "rpe_source": "user", "tss": 40.0}
    saved = _resync(row, source="strava", sport="run", duration_seconds=3600, hr_zone_2_pct=100, rpe=3, rpe_source="vendor")
    assert "rpe" not in saved and "rpe_source" not in saved
    assert saved["strain_load_nm"] == round(60 * 0.9 * 0.35, 2)


def test_a_coach_rpe_also_survives_a_vendor_resync():
    row = {"id": "w1", "primary_source": "garmin", "rpe": 7, "rpe_source": "coach"}
    saved = _resync(row, source="garmin", sport="run", duration_seconds=3600, rpe=4, rpe_source="vendor")
    assert "rpe" not in saved


def test_a_vendor_rpe_fills_and_updates_a_vendor_one():
    row = {"id": "w1", "primary_source": "strava", "rpe": 4, "rpe_source": "vendor"}
    saved = _resync(row, source="strava", sport="run", duration_seconds=3600, hr_zone_2_pct=100, rpe=6, rpe_source="vendor")
    assert saved["rpe"] == 6 and saved["rpe_source"] == "vendor"


def test_a_resync_without_rpe_keeps_the_stored_one_for_strain():
    row = {"id": "w1", "primary_source": "garmin", "rpe": 8, "rpe_source": "user"}
    saved = _resync(row, source="garmin", sport="row", duration_seconds=3600, hr_zone_3_pct=100)
    assert "rpe" not in saved
    assert saved["strain_load_nm"] == round(60 * 0.8 * 0.30, 2)


def test_a_zoneless_workout_keeps_its_strain_on_a_plain_resync_but_rescores_on_recompute():
    row = {"id": "w1", "primary_source": "garmin", "strain_score": 12}
    assert "strain_score" not in _resync(dict(row), source="garmin", sport="strength", duration_seconds=1800)
    payload = _base_payload(source="garmin", sport="strength", duration_seconds=1800)
    p1, p2, p3 = _patch_common(row=dict(row))
    with p1, p2, p3 as upd:
        _run_async(processing.process_and_save_workout(payload, "a", _NoAnchorsDb(), skip_tss_recalc=True, skip_daily_strain_refresh=True, recompute=True))
    saved = upd.call_args[0][2]
    assert saved["strain_load_cv"] == 0 and saved["strain_load_nm"] == round(30 * 0.6 * 0.6, 2)


def test_strava_perceived_exertion_maps_to_a_vendor_rpe():
    start = datetime(2026, 5, 20, 10, tzinfo=timezone.utc)
    p = _workout_payload_from_strava({"perceived_exertion": 7, "name": "x"}, 1, "run", start, start, 3600, {})
    assert p.rpe == 7 and p.rpe_source == "vendor"
    for bad in (None, 0, 11, "hard", True):
        p = _workout_payload_from_strava({"perceived_exertion": bad}, 1, "run", start, start, 3600, {})
        assert p.rpe is None and p.rpe_source is None


def test_garmin_self_evaluation_rpe_is_divided_by_ten_when_present():
    base = {"activityId": 9, "startTimeGMT": "2026-05-20 10:00:00", "duration": 3600, "activityType": {"typeKey": "running"}}
    assert build_workout_payload({**base, "directWorkoutRpe": 70}).rpe == 7
    assert build_workout_payload({**base, "directWorkoutRpe": 70}).rpe_source == "vendor"
    assert build_workout_payload({**base, "summaryDTO": {"directWorkoutRpe": 50}}).rpe == 5
    assert build_workout_payload(base).rpe is None
    assert build_workout_payload({**base, "directWorkoutRpe": 0}).rpe is None


def test_coach_rpe_is_validated():
    assert parse_coach_rpe(None) is None
    assert parse_coach_rpe("7.25") == 7.2
    for bad in (0, 11, "hard", True):
        with pytest.raises(ValueError):
            parse_coach_rpe(bad)


def test_payload_rpe_is_bounded_and_one_decimal():
    assert WorkoutUpdatePayload(rpe=6.66).rpe == 6.7
    for bad in (0, 0.5, 10.5, -1):
        with pytest.raises(ValueError):
            WorkoutUpdatePayload(rpe=bad)
    with pytest.raises(ValueError):
        WorkoutPayload(source="manual", sport="run", started_at="2026-05-20T10:00:00Z", rpe_source="admin")


# --- API: PATCH / POST ----------------------------------------------------------------------------


class _Query:
    def __init__(self, db, table):
        self.db, self.table, self._filters, self._single, self._update = db, table, {}, False, None

    def select(self, *_a, **_k):
        return self

    def eq(self, col, val):
        self._filters[col] = val
        return self

    def maybe_single(self):
        self._single = True
        return self

    def update(self, payload):
        self._update = payload
        return self

    def execute(self):
        row = self.db.row
        match = all(row.get(k) == v for k, v in self._filters.items())
        if self._update is not None:
            if not match:
                return SimpleNamespace(data=[])
            self.db.updates.append(dict(self._update))
            row.update(self._update)
            return SimpleNamespace(data=[dict(row)])
        if self._single:
            return SimpleNamespace(data=dict(row)) if match else None
        return SimpleNamespace(data=[dict(row)] if match else [])


class _Db:
    def __init__(self, **row):
        self.row = {
            "id": "11111111-1111-4111-8111-111111111111", "athlete_id": "me", "source": "strava", "sport": "strength",
            "started_at": "2026-05-20T10:00:00+00:00", "ended_at": "2026-05-20T11:00:00+00:00",
            "duration_seconds": 3600, "tss": 30.0, "hr_zone_1_pct": 100, "strain_score": 29,
            "rpe": None, "rpe_source": None, **row,
        }
        self.updates: list[dict] = []

    def table(self, name):
        assert name == "workouts"
        return _Query(self, name)


@pytest.fixture
def client(monkeypatch):
    calls = []
    monkeypatch.setattr(workouts_router, "recalculate_tss_history", lambda *a, **_k: calls.append("tss"))
    monkeypatch.setattr(workouts_router, "_refresh_daily_strain_for_instant_sync", lambda *a: calls.append("day"))
    monkeypatch.setattr(workouts_router, "invalidate_athlete_caches", lambda *a, **k: None)
    monkeypatch.setattr(workouts_router, "bump_body_cache_sync", lambda *a: None)
    app.dependency_overrides[get_current_athlete] = lambda: "me"
    try:
        with TestClient(app) as c:
            c.calls = calls
            yield c
    finally:
        app.dependency_overrides = {}


def _patch(client, db, body, wid="11111111-1111-4111-8111-111111111111"):
    app.dependency_overrides[get_user_db] = lambda: db
    return client.patch(f"/v1/workouts/{wid}", json=body)


def test_patch_rpe_recomputes_the_workout_strain_and_refreshes_the_day(client):
    db = _Db()
    res = _patch(client, db, {"rpe": 9})
    assert res.status_code == 200
    saved = db.updates[-1]
    assert saved["rpe"] == 9 and saved["rpe_source"] == "user"
    expected = alg.workout_strain_fields("strength", 3600, {1: 100}, 9)
    assert {k: saved[k] for k in expected} == expected
    assert saved["strain_score"] > 29
    assert "tss" not in saved  # TSS is never touched by RPE
    body = res.json()["workout"]
    assert body["rpe"] == 9 and body["strain_load_nm"] == expected["strain_load_nm"]
    assert "day" in client.calls


def test_patch_rpe_null_clears_it_and_falls_back_to_the_default(client):
    db = _Db(rpe=9, rpe_source="user")
    assert _patch(client, db, {"rpe": None}).status_code == 200
    saved = db.updates[-1]
    # The clear is the athlete's: rpe_source stays 'user' so a vendor re-sync can't refill it.
    assert saved["rpe"] is None and saved["rpe_source"] == "user"
    assert saved["strain_load_nm"] == round(60 * 0.6 * 0.6, 2)


@pytest.mark.parametrize("bad", [0, 11, 10.5, "hard", True])
def test_patch_rpe_rejects_out_of_range(client, bad):
    db = _Db()
    assert _patch(client, db, {"rpe": bad}).status_code == 422
    assert db.updates == []


def test_patch_another_athletes_workout_is_404(client):
    db = _Db(athlete_id="someone-else")
    assert _patch(client, db, {"rpe": 5}).status_code == 404
    assert db.updates == []


def test_patch_ignores_client_strain_fields(client):
    db = _Db()
    res = _patch(client, db, {"rpe": 5, "strain_score": 99, "strain_load_nm": 500, "strain_load_cv": 1, "rpe_source": "vendor"})
    assert res.status_code == 200
    saved = db.updates[-1]
    assert saved["rpe_source"] == "user"
    assert saved == {**saved, **alg.workout_strain_fields("strength", 3600, {1: 100}, 5)}


def test_patch_without_strain_inputs_leaves_strain_alone(client):
    db = _Db()
    assert _patch(client, db, {"title": "Leg day"}).status_code == 200
    assert "strain_score" not in db.updates[-1]


def test_post_forces_the_rpe_source_to_user(client, monkeypatch):
    seen = []

    async def _fake_save(payload, athlete_id, db, *a, **k):
        seen.append(payload)

    monkeypatch.setattr(workouts_router, "process_and_save_workout", _fake_save)
    app.dependency_overrides[get_user_db] = lambda: _Db()
    res = client.post(
        "/v1/workouts",
        json={"source": "manual", "sport": "strength", "started_at": "2026-05-20T10:00:00Z", "duration_seconds": 2700, "rpe": 8, "rpe_source": "vendor"},
    )
    assert res.status_code == 200
    assert seen[0].rpe == 8 and seen[0].rpe_source == "user"


def test_workout_list_includes_rpe_and_loads():
    cols = workouts_router._WORKOUT_LIST_COLUMNS
    for c in ("rpe", "rpe_source", "strain_load_cv", "strain_load_nm"):
        assert c in cols
