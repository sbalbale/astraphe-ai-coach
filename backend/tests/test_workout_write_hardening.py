"""Security review fixes for per-workout RPE / strain writes (rpe-strain.md findings 1, 3, 4, 5)."""

from __future__ import annotations

import pytest

from app.main import app
from app.dependencies import get_user_db
from app.models.workout import ClientWorkoutPayload, WorkoutPayload, WorkoutUpdatePayload
from app.routers import workouts as workouts_router
from app.services import coach_workout_data as cwd
from tests.test_coach_workout_data_extra import _athlete_db
from tests.test_strain_neuromuscular import _Db, _patch, _resync, client  # noqa: F401 (fixture)


# --- 1. PATCH only rebuilds the PMC when TSS can change; writes are rate limited -------------------


def test_rpe_only_patch_refreshes_the_day_but_not_the_pmc(client):
    assert _patch(client, _Db(), {"rpe": 7}).status_code == 200
    assert "tss" not in client.calls
    assert "day" in client.calls


def test_title_only_patch_recomputes_nothing(client):
    assert _patch(client, _Db(), {"title": "Leg day"}).status_code == 200
    assert client.calls == []


@pytest.mark.parametrize(
    "body",
    [{"tss": 55}, {"duration_seconds": 1800}, {"started_at": "2026-05-21T10:00:00Z"}, {"sport": "run"}, {"avg_hr": 150}],
)
def test_tss_affecting_patch_rebuilds_the_pmc(client, body):
    assert _patch(client, _Db(), body).status_code == 200
    assert "tss" in client.calls and "day" in client.calls


def test_workout_writes_are_rate_limited_per_athlete(client):
    db = _Db()
    limit = workouts_router.WORKOUT_WRITES_PER_MINUTE
    for _ in range(limit):
        assert _patch(client, db, {"rpe": 5}).status_code == 200
    res = _patch(client, db, {"rpe": 6})
    assert res.status_code == 429
    # POST shares the same budget.
    app.dependency_overrides[get_user_db] = lambda: db
    res = client.post("/v1/workouts", json={"source": "manual", "sport": "run", "started_at": "2026-05-20T10:00:00Z"})
    assert res.status_code == 429


# --- 3. Bounded workout numbers ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [{"hr_zone_1_pct": 101}, {"hr_zone_2_pct": -1}, {"avg_hr": 40000}, {"avg_power_w": -5}, {"distance_m": -1}, {"tss": -3}],
)
def test_patch_rejects_out_of_range_numbers(client, body):
    db = _Db()
    assert _patch(client, db, body).status_code == 422
    assert db.updates == []


def test_post_rejects_out_of_range_numbers(client):
    app.dependency_overrides[get_user_db] = lambda: _Db()
    res = client.post(
        "/v1/workouts",
        json={"source": "manual", "sport": "run", "started_at": "2026-05-20T10:00:00Z", "hr_zone_3_pct": 250},
    )
    assert res.status_code == 422


def test_vendor_payload_drops_odd_numbers_instead_of_failing_ingest():
    p = WorkoutPayload(
        source="strava", sport="run", started_at="2026-05-20T10:00:00Z", duration_seconds=3600,
        avg_hr=400, max_hr=-1, average_watts=-20, hr_zone_2_pct=140, hr_zone_3_pct=60,
        distance_m=float("nan"), tss=float("inf"),
    )
    assert (p.average_hr, p.max_hr, p.average_power, p.hr_zone_2_pct, p.distance_m, p.tss) == (None,) * 6
    assert p.hr_zone_3_pct == 60 and p.duration_seconds == 3600
    with pytest.raises(ValueError):
        ClientWorkoutPayload(source="manual", sport="run", started_at="2026-05-20T10:00:00Z", avg_hr=400)


def test_update_payload_accepts_legitimate_values():
    p = WorkoutUpdatePayload(hr_zone_1_pct=0, hr_zone_5_pct=100, avg_hr=190, avg_power_w=1500, distance_m=0)
    assert p.hr_zone_5_pct == 100 and p.average_power == 1500


# --- 4. Coach-supplied numbers are range-checked ----------------------------------------------------


@pytest.mark.parametrize(
    "args,msg",
    [
        ({"tss": float("nan")}, "tss must be between 0 and 1000"),
        ({"tss": 5000}, "tss must be between 0 and 1000"),
        ({"tss": "lots"}, "tss must be a number"),
        ({"avg_hr": 300}, "avg_hr must be between 20 and 250"),
        ({"max_hr": True}, "max_hr must be a number"),
        ({"avg_power_w": 9000}, "avg_power_w must be between 0 and 2500"),
        ({"norm_power_w": -1}, "norm_power_w must be between 0 and 2500"),
        ({"distance_m": -10}, "distance_m must be at least 0"),
        ({"duration_minutes": 2000}, "duration_minutes must be between 1 and 1440"),
        ({"duration_minutes": float("inf")}, "duration_minutes must be between 1 and 1440"),
    ],
)
def test_coach_update_rejects_bad_numbers(args, msg):
    with pytest.raises(ValueError, match=msg):
        cwd._workout_patch_from_args(None, "a", {"started_at": "2026-05-20T10:00:00+00:00"}, args)


def test_coach_update_keeps_good_numbers():
    update = cwd._workout_patch_from_args(
        None, "a", {"started_at": "2026-05-20T10:00:00+00:00"},
        {"tss": "62.5", "avg_hr": 151.4, "duration_minutes": 45, "distance_m": 0},
    )
    assert update["tss"] == 62.5 and update["avg_hr"] == 151 and update["duration_seconds"] == 2700
    assert update["distance_m"] == 0.0


@pytest.mark.parametrize(
    "extra,msg",
    [
        ({"tss": -5}, "tss must be"),
        ({"tss": float("nan")}, "tss must be"),
        ({"avg_hr": "fast"}, "avg_hr must be a number"),
        ({"max_hr": 10}, "max_hr must be between 20 and 250"),
        ({"distance_m": float("inf")}, "distance_m must be"),
        ({"avg_power_w": float("inf")}, "avg_power_w"),
        ({"duration_minutes": float("inf")}, "duration_minutes must be an integer"),
    ],
)
def test_coach_log_rejects_bad_numbers(extra, msg):
    args = {"sport": "run", "duration_minutes": 30, **extra}
    with pytest.raises(ValueError, match=msg):
        cwd.build_log_workout_payload(_athlete_db(), "athlete-1", args)


def test_coach_log_bad_number_is_a_tool_error_not_a_crash():
    out = cwd.log_workout_sync(_athlete_db(), "athlete-1", {"sport": "run", "duration_minutes": 30, "tss": "nan"})
    assert "tss must be" in out["error"]


# --- 5. A cleared user RPE stays cleared through a vendor re-sync -----------------------------------


def test_a_cleared_user_rpe_is_not_refilled_by_a_vendor_resync():
    row = {"id": "w1", "primary_source": "strava", "rpe": None, "rpe_source": "user"}
    saved = _resync(row, source="strava", sport="run", duration_seconds=3600, rpe=8, rpe_source="vendor")
    assert "rpe" not in saved and "rpe_source" not in saved


def test_a_vendor_rpe_still_fills_a_workout_nobody_rated():
    row = {"id": "w1", "primary_source": "strava", "rpe": None, "rpe_source": None}
    saved = _resync(row, source="strava", sport="run", duration_seconds=3600, rpe=8, rpe_source="vendor")
    assert saved["rpe"] == 8 and saved["rpe_source"] == "vendor"


# --- POST saves before answering (the app refetches straight after) --------------------------------


def test_post_saves_the_workout_before_responding(client, monkeypatch):
    saved: list = []

    async def fake_save(payload, athlete_id, db, *a, **k):
        saved.append(payload)
        return "w-new"

    monkeypatch.setattr(workouts_router, "process_and_save_workout", fake_save)
    app.dependency_overrides[get_user_db] = lambda: _Db()
    res = client.post(
        "/v1/workouts",
        json={"source": "manual", "sport": "strength", "started_at": "2026-05-20T10:00:00Z", "duration_seconds": 2700, "rpe": 7},
    )
    assert res.status_code == 200
    assert res.json()["workout_id"] == "w-new"
    assert len(saved) == 1 and saved[0].rpe == 7 and saved[0].rpe_source == "user"
