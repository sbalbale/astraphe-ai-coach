"""Heart-rate anchor changes (max / resting / threshold HR, zone method) re-score heart-rate
TSS and rebuild the PMC and daily strain; unchanged anchors and FTP edits don't take this path."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.routers import athlete as athlete_router
from app.services import anchor_history
from tests.test_athlete_router import _AthleteDb, _override, _teardown

_PROFILE = {
    "ftp_watts": 250,
    "threshold_pace": None,
    "measurement_units": "metric",
    "timezone_offset_min": 0,
    "max_hr": 190,
    "resting_hr": 50,
    "threshold_hr": 165,
    "threshold_hr_source": "manual",
    "hr_zone_method": "lthr",
    "gender": "male",
}
_ZONES = {"hr_zone_1_pct": 20, "hr_zone_2_pct": 40, "hr_zone_3_pct": 30, "hr_zone_4_pct": 10, "hr_zone_5_pct": 0}


class _Q:
    def __init__(self, db, table):
        self.db, self.table, self.payload, self.id = db, table, None, None

    def select(self, *_a, **_k):
        return self

    def eq(self, col, val):
        if col == "id":
            self.id = val
        return self

    def gte(self, *_a, **_k):
        return self

    def order(self, *_a, **_k):
        return self

    def range(self, *_a, **_k):
        return self

    def maybe_single(self):
        return self

    def update(self, payload):
        self.payload = payload
        return self

    def execute(self):
        if self.table == "athletes":
            return SimpleNamespace(data=dict(self.db.profile))
        if self.table == "athlete_anchor_history":
            return SimpleNamespace(data=[])
        if self.payload is not None:
            self.db.writes.append((self.id, self.payload))
            return SimpleNamespace(data=[])
        return SimpleNamespace(data=list(self.db.workouts))


class _Db:
    def __init__(self, workouts, **profile):
        self.profile = {**_PROFILE, **profile}
        self.workouts = workouts
        self.writes: list = []

    def table(self, name):
        return _Q(self, name)


def _hr_run(**kw):
    """A run without pace: scored from its heart-rate zones."""
    return {"id": "hr1", "sport": "run", "started_at": "2026-10-01T07:00:00+00:00", "duration_seconds": 3600,
            "avg_pace_sec_km": None, "tss": 0, **_ZONES, **kw}


def _power_ride():
    return {"id": "bike1", "sport": "bike", "started_at": "2026-10-02T07:00:00+00:00", "duration_seconds": 3600,
            "norm_power_w": 200, "tss": 10.0, **_ZONES}


# --- rescore_tss(hr=True) --------------------------------------------------------------------


def test_hr_rescore_scores_an_hr_only_workout_and_leaves_power_alone():
    db = _Db([_hr_run(), _power_ride()])
    changes = anchor_history.rescore_tss(db, "a1", hr=True)
    assert [c[0] for c in changes] == ["hr1"]
    assert changes[0][1] == 0 and changes[0][2] > 0
    assert db.writes == [("hr1", {"tss": changes[0][2]})]


def test_hr_rescore_moves_tss_with_the_threshold():
    low = anchor_history.rescore_tss(_Db([_hr_run()], threshold_hr=170), "a1", hr=True, apply=False)[0][2]
    high = anchor_history.rescore_tss(_Db([_hr_run()], threshold_hr=150), "a1", hr=True, apply=False)[0][2]
    assert high > low


def test_hr_rescore_keeps_a_hand_edited_tss_and_never_zeroes_one():
    edited = _hr_run(tss=55.0, user_edited_fields=["tss"])
    assert anchor_history.rescore_tss(_Db([edited]), "a1", hr=True) == []
    # Anchors that can't score (no threshold) leave the stored TSS.
    assert anchor_history.rescore_tss(_Db([_hr_run(tss=40.0)], threshold_hr=None), "a1", hr=True) == []


def test_ftp_rescore_still_skips_hr_workouts():
    """The FTP / pace path is unchanged: heart-rate-scored workouts aren't touched by it."""
    db = _Db([_hr_run(), _power_ride()])
    changes = anchor_history.rescore_tss(db, "a1")
    assert [c[0] for c in changes] == ["bike1"]


def test_hr_rescore_and_rebuild_rebuilds_pmc_and_daily_strain():
    db = _Db([_hr_run()])
    with patch("app.services.processing.recalculate_tss_history") as pmc, patch(
        "app.services.processing.refresh_all_daily_strain_sync"
    ) as strain:
        assert anchor_history.rescore_hr_and_rebuild(db, "a1") == 1
    pmc.assert_called_once_with("a1", db)
    strain.assert_called_once_with(db, "a1")


def test_hr_rescore_without_tss_changes_still_refreshes_strain():
    """All-day heart-rate strain reads the zones even when no workout TSS moves."""
    db = _Db([])
    with patch("app.services.processing.recalculate_tss_history") as pmc, patch(
        "app.services.processing.refresh_all_daily_strain_sync"
    ) as strain:
        assert anchor_history.rescore_hr_and_rebuild(db, "a1") == 0
    pmc.assert_not_called()
    strain.assert_called_once()


def test_hr_anchors_changed():
    base = {"max_hr": 190, "resting_hr": 50, "threshold_hr": 165, "hr_zone_method": "lthr"}
    assert not anchor_history.hr_anchors_changed(base, dict(base))
    for k, v in (("max_hr", 192), ("resting_hr", 48), ("threshold_hr", 170), ("hr_zone_method", "hrr")):
        assert anchor_history.hr_anchors_changed(base, {**base, k: v})


def test_a_change_during_a_running_rescore_runs_it_again(monkeypatch):
    runs: list = []

    def _rescore(db, aid):
        runs.append(aid)
        if len(runs) == 1:  # a second change lands mid-run
            assert anchor_history._claim_hr_rescore(aid) is False

    monkeypatch.setattr(anchor_history, "rescore_hr_and_rebuild", _rescore)
    assert anchor_history._claim_hr_rescore("a1")
    anchor_history._run_hr_rescore(object(), "a1")
    assert runs == ["a1", "a1"]
    assert anchor_history._claim_hr_rescore("a1")  # released
    anchor_history._run_hr_rescore(object(), "a1")


# --- PATCH /v1/athlete/profile and PUT /v1/athlete/zones -------------------------------------

_BEFORE = {"max_hr": 190, "resting_hr": 50, "threshold_hr": 165, "hr_zone_method": "lthr"}


def _patch_profile(body, fresh):
    db = _AthleteDb()
    q = db.table("athletes")
    _override(db, email=None)
    admin = MagicMock()
    with patch.object(athlete_router, "_cache_del", AsyncMock()), patch.object(
        athlete_router, "_increment_zones_version", AsyncMock()
    ), patch.object(athlete_router, "invalidate_athlete_caches", AsyncMock()), patch.object(
        athlete_router, "_fetch_hr_anchors_sync", return_value=dict(_BEFORE)
    ), patch.object(
        q, "execute", side_effect=[SimpleNamespace(data=[{"id": "athlete-1"}]), SimpleNamespace(data=fresh)]
    ), patch.object(athlete_router, "get_admin_db", return_value=admin), patch.object(
        athlete_router, "athlete_local_date", return_value=date(2026, 11, 10)
    ), patch.object(athlete_router, "record_anchor_change"), patch.object(
        athlete_router, "spawn_background"
    ) as spawn, patch.object(athlete_router, "rescore_and_rebuild", MagicMock()), patch.object(
        athlete_router, "schedule_hr_rescore"
    ) as hr:
        try:
            with TestClient(app) as client:
                res = client.patch("/v1/athlete/profile", json=body)
        finally:
            _teardown()
    assert res.status_code == 200, res.text
    return admin, spawn, hr


@pytest.mark.parametrize(
    "body",
    [{"max_hr": 195}, {"threshold_hr": 170}, {"resting_hr": 46}, {"hr_zone_method": "hrr"}],
)
def test_changing_an_hr_anchor_schedules_the_hr_rescore(body):
    admin, spawn, hr = _patch_profile(body, {"id": "athlete-1", **_BEFORE, **body})
    hr.assert_called_once_with(admin, "athlete-1")
    spawn.assert_not_called()  # the FTP / pace re-score isn't involved


def test_resending_the_same_hr_anchor_does_not_rescore():
    _admin, spawn, hr = _patch_profile({"max_hr": 190}, {"id": "athlete-1", **_BEFORE})
    hr.assert_not_called()
    spawn.assert_not_called()


def test_ftp_change_keeps_its_dated_rescore_and_skips_the_hr_one():
    _admin, spawn, hr = _patch_profile({"ftp_watts": 260}, {"id": "athlete-1", "ftp_watts": 260, **_BEFORE})
    spawn.assert_called_once()
    hr.assert_not_called()


def _put_zones(body):
    db = _AthleteDb()
    db.table("athletes")._rows = [{"id": "athlete-1"}]
    _override(db)
    admin = MagicMock()
    with patch.object(athlete_router, "_cache_del", AsyncMock()), patch.object(
        athlete_router, "_increment_zones_version", AsyncMock()
    ), patch.object(athlete_router, "invalidate_athlete_caches", AsyncMock()), patch.object(
        athlete_router, "_fetch_hr_anchors_sync", return_value=dict(_BEFORE)
    ), patch.object(athlete_router, "get_admin_db", return_value=admin), patch.object(
        athlete_router, "schedule_hr_rescore"
    ) as hr:
        try:
            with TestClient(app) as client:
                res = client.put("/v1/athlete/zones", json=body)
        finally:
            _teardown()
    assert res.status_code == 200, res.text
    return admin, hr


def test_zones_method_change_schedules_the_hr_rescore():
    admin, hr = _put_zones({"method": "hrr"})
    hr.assert_called_once_with(admin, "athlete-1")


def test_zones_put_with_the_same_values_does_not_rescore():
    _admin, hr = _put_zones({"method": "lthr", "max_hr": 190})
    hr.assert_not_called()


# --- auto-filled anchors ---------------------------------------------------------------------


def test_schedule_from_sync_code_uses_a_thread_and_clears_caches(monkeypatch):
    ran: list = []
    monkeypatch.setattr(anchor_history, "rescore_hr_and_rebuild", lambda db, aid: ran.append(("rescore", aid)))
    import app.services.athlete_profile as ap

    monkeypatch.setattr(ap, "_invalidate_profile_caches_sync", lambda aid: ran.append(("caches", aid)))
    monkeypatch.setattr(
        anchor_history.threading, "Thread", lambda target, name, daemon: SimpleNamespace(start=target)
    )
    assert anchor_history.schedule_hr_rescore(object(), "a-sync") is True
    assert ran == [("rescore", "a-sync"), ("caches", "a-sync")]
