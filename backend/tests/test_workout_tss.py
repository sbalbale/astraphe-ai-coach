"""TSS is re-scored when a workout's duration / power / zones are edited (app PATCH and the
coach's update_workout), the same way ingest scores it, with no sport multipliers."""
from __future__ import annotations

from unittest.mock import patch

from app.services import algorithms as alg
from app.services import coach_workout_data as cwd
from app.services import workout_tss
from app.services.workout_tss import compute_workout_tss, recomputed_tss_for_edit
from tests.test_strain_neuromuscular import _Db, _patch, client  # noqa: F401 (fixture)

ATHLETE = {
    "ftp_watts": 250, "max_hr": 190, "resting_hr": 50, "threshold_hr": 170,
    "threshold_pace": "5:00", "measurement_units": "metric", "gender": "male", "timezone_offset_min": 0,
}


def test_bike_is_power_tss_from_np_and_ftp():
    row = {"sport": "bike", "duration_seconds": 3600, "norm_power_w": 250, "started_at": "2026-05-20T10:00:00Z"}
    assert compute_workout_tss(row, ATHLETE) == alg.compute_tss_power(3600, 250, 250)


def test_run_is_rtss_from_pace():
    row = {"sport": "run", "duration_seconds": 3000, "avg_pace_sec_km": 330, "started_at": "2026-05-20T10:00:00Z"}
    assert compute_workout_tss(row, ATHLETE) == alg.compute_trss_pace(
        duration_sec=3000, avg_pace_sec_km=330.0, threshold_pace_sec_km=300.0
    )


def test_strength_uses_hr_zones_without_a_sport_multiplier():
    row = {"sport": "strength", "duration_seconds": 3600, "hr_zone_0_pct": 10, "hr_zone_1_pct": 40,
           "hr_zone_2_pct": 50, "started_at": "2026-05-20T10:00:00Z"}
    expected = alg.compute_hrss_from_zones(
        zone_minutes={1: 30.0, 2: 30.0, 3: 0.0, 4: 0.0, 5: 0.0},  # zone 0 counts as zone 1
        max_hr=190, resting_hr=50, threshold_hr=170, sport="strength", gender="male",
        threshold_hr_source=None, hr_zone_method=None,
    )
    assert compute_workout_tss(row, ATHLETE) == expected


def test_ftp_on_the_workout_date_comes_from_anchor_history():
    row = {"sport": "bike", "duration_seconds": 3600, "norm_power_w": 200, "started_at": "2026-05-20T10:00:00Z"}
    history = [{"effective_from": "2026-01-01", "ftp_watts": 200}, {"effective_from": "2026-06-01", "ftp_watts": 300}]
    assert compute_workout_tss(row, ATHLETE, history) == alg.compute_tss_power(3600, 200, 200)


def test_edit_without_scoring_inputs_or_with_explicit_tss_keeps_tss():
    assert recomputed_tss_for_edit(None, "a", {"tss": 40}, {"title": "x"}) is None
    assert recomputed_tss_for_edit(None, "a", {"tss": 40}, {"duration_seconds": 10, "tss": 12}) is None


def test_an_edit_that_scores_nothing_keeps_the_stored_tss():
    with patch.object(workout_tss, "_fetch_athlete_for_workout_sync", return_value={}), patch.object(
        workout_tss, "load_history", return_value=[]
    ):
        assert recomputed_tss_for_edit(None, "a", {"sport": "other", "tss": 40}, {"duration_seconds": 60}) is None


def test_patch_duration_rescores_tss(client):
    """PATCH duration used to recompute strain and the PMC from the old TSS."""
    db = _Db()  # strength, 60 min, 100% zone 1, tss 30
    with patch.object(workout_tss, "_fetch_athlete_for_workout_sync", return_value=ATHLETE), patch.object(
        workout_tss, "load_history", return_value=[]
    ):
        res = _patch(client, db, {"duration_seconds": 7200})
    assert res.status_code == 200
    saved = db.updates[-1]
    expected = compute_workout_tss({**db.row, "duration_seconds": 7200}, ATHLETE)
    assert saved["tss"] == round(expected, 2) and saved["tss"] != 30.0
    assert "tss" in client.calls  # and the PMC is rebuilt from it


def test_patch_explicit_tss_wins(client):
    db = _Db()
    with patch.object(workout_tss, "_fetch_athlete_for_workout_sync", return_value=ATHLETE), patch.object(
        workout_tss, "load_history", return_value=[]
    ):
        res = _patch(client, db, {"duration_seconds": 7200, "tss": 99})
    assert res.status_code == 200
    assert db.updates[-1]["tss"] == 99


def test_patch_non_uuid_id_is_422(client):
    assert _patch(client, _Db(), {"title": "x"}, wid="w1").status_code == 422


def test_coach_update_workout_rescores_tss():
    row = {"id": "w1", "sport": "bike", "started_at": "2026-05-20T10:00:00Z", "duration_seconds": 3600,
           "norm_power_w": 200, "tss": 64.0}
    updates = []

    class _Q:
        def update(self, payload):
            updates.append(payload)
            return self

        def eq(self, *_a):
            return self

        def execute(self):
            return None

    class _DbStub:
        def table(self, _name):
            return _Q()

    with patch.object(cwd, "resolve_workout_row", return_value=row), patch.object(
        cwd, "fetch_workout_by_id", return_value=row
    ), patch.object(cwd, "recalculate_tss_history"), patch.object(
        cwd, "_refresh_daily_strain_for_instant_sync"
    ), patch.object(workout_tss, "_fetch_athlete_for_workout_sync", return_value=ATHLETE), patch.object(
        workout_tss, "load_history", return_value=[]
    ):
        result = cwd.update_workout_sync(_DbStub(), "athlete-1", {"workout_id": "w1", "norm_power_w": 250})
    assert result["status"] == "updated"
    assert updates[0]["tss"] == round(alg.compute_tss_power(3600, 250, 250), 2)
