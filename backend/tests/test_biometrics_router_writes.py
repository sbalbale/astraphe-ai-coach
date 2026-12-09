"""POST /v1/biometrics/daily, DELETE /v1/biometrics/sleep-periods/{id}, and the
DailyBiometrics bounds (strict for the app, tolerant for vendor ingest)."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app.dependencies import get_current_athlete, get_user_db
from app.main import app
from app.models.biometrics import ClientDailyBiometrics, DailyBiometrics
from app.routers import biometrics as biometrics_router

PERIOD_ID = "77777777-7777-4777-8777-777777777777"


class _Query:
    def __init__(self, db, name):
        self.db, self.name = db, name
        self.filters: list[tuple] = []
        self.op = "select"
        self.payload = None
        self.single = False

    def select(self, *_a, **_k):
        return self

    def eq(self, col, val):
        self.filters.append(("eq", col, val))
        return self

    def neq(self, col, val):
        self.filters.append(("neq", col, val))
        return self

    def maybe_single(self):
        self.single = True
        return self

    def delete(self):
        self.op = "delete"
        return self

    def update(self, payload):
        self.op, self.payload = "update", payload
        return self

    def _match(self, row):
        for op, col, val in self.filters:
            if op == "eq" and row.get(col) != val:
                return False
            if op == "neq" and row.get(col) == val:
                return False
        return True

    def execute(self):
        rows = self.db.tables.setdefault(self.name, [])
        hits = [r for r in rows if self._match(r)]
        self.db.calls.append((self.name, self.op, list(self.filters), self.payload))
        if self.op == "delete":
            self.db.tables[self.name] = [r for r in rows if r not in hits]
            return SimpleNamespace(data=hits)
        if self.op == "update":
            for r in hits:
                r.update(self.payload)
            return SimpleNamespace(data=hits)
        if self.single:
            return SimpleNamespace(data=dict(hits[0])) if hits else None  # like postgrest maybe_single
        return SimpleNamespace(data=hits)


class _Db:
    def __init__(self, **tables):
        self.tables = {k: list(v) for k, v in tables.items()}
        self.calls: list = []

    def table(self, name):
        return _Query(self, name)


@pytest.fixture
def client():
    app.dependency_overrides[get_current_athlete] = lambda: "athlete-1"
    with patch.object(biometrics_router, "invalidate_athlete_caches", AsyncMock()):
        try:
            with TestClient(app) as c:
                yield c
        finally:
            app.dependency_overrides = {}


def _use(db):
    app.dependency_overrides[get_user_db] = lambda: db


NIGHT = {
    "date": "2026-12-08",
    "sleep_bedtime": "2026-12-07T23:00:00Z",
    "sleep_wakeup": "2026-12-08T06:30:00Z",
    "sleep_duration_min": 450,
    "sleep_in_bed_min": 450,
}


# --- POST /daily ----------------------------------------------------------------------------


def test_post_daily_saves_before_responding_and_reports_failures(client):
    """Was a BackgroundTask: the app's refetch raced it and a failure was lost."""
    _use(_Db())
    with patch.object(biometrics_router, "process_and_save_biometrics", side_effect=RuntimeError("db down")):
        res = client.post("/v1/biometrics/daily", json={"date": "2026-12-08", "source": "manual", "resting_hr": 50})
    assert res.status_code == 500


def test_post_daily_forces_source_manual(client):
    _use(_Db())
    with patch.object(biometrics_router, "process_and_save_biometrics") as save:
        res = client.post("/v1/biometrics/daily", json={"date": "2026-12-08", "source": "garmin", "resting_hr": 50})
    assert res.status_code == 200
    assert save.call_args.args[0].source == "manual"


@pytest.mark.parametrize(
    "extra",
    [
        {"resting_hr": 5},
        {"hrv_rmssd": 900},
        {"spo2_pct": 20},
        {"sleep_deep_pct": 140},
        {"sleep_duration_min": 2000},
        {"weight_kg": 5},
        {"sleep_bedtime": "2026-12-08T07:00:00Z", "sleep_wakeup": "2026-12-08T06:00:00Z"},
    ],
)
def test_post_daily_rejects_out_of_range_values(client, extra):
    _use(_Db())
    with patch.object(biometrics_router, "process_and_save_biometrics") as save:
        res = client.post("/v1/biometrics/daily", json={"date": "2026-12-08", "source": "manual", **extra})
    assert res.status_code == 422
    save.assert_not_called()


def test_relogging_a_manual_night_replaces_it(client):
    """22:00-06:30 then 23:00-06:30 for the same night was two periods, summed to ~16 h."""
    db = _Db(
        sleep_periods=[
            {"id": "p-old", "athlete_id": "athlete-1", "date": "2026-12-08", "source": "manual",
             "is_nap": False, "external_id": "manual_1765144800.0"},
            {"id": "p-nap", "athlete_id": "athlete-1", "date": "2026-12-08", "source": "manual",
             "is_nap": True, "external_id": "manual_nap"},
            {"id": "p-garmin", "athlete_id": "athlete-1", "date": "2026-12-08", "source": "garmin",
             "is_nap": False, "external_id": "garmin:2026-12-08"},
        ]
    )
    _use(db)
    with patch.object(biometrics_router, "process_and_save_biometrics") as save:
        res = client.post("/v1/biometrics/daily", json={**NIGHT, "source": "manual"})
    assert res.status_code == 200
    assert save.call_args.args[0].external_id == "manual_2026-12-08"
    left = {p["id"] for p in db.tables["sleep_periods"]}
    assert left == {"p-nap", "p-garmin"}  # only the earlier manual night goes


def test_manual_nap_keeps_its_own_key(client):
    db = _Db(sleep_periods=[{"id": "p-old", "athlete_id": "athlete-1", "date": "2026-12-08",
                             "source": "manual", "is_nap": False, "external_id": "manual_x"}])
    _use(db)
    with patch.object(biometrics_router, "process_and_save_biometrics") as save:
        res = client.post(
            "/v1/biometrics/daily", json={**NIGHT, "is_nap": True, "external_id": "evil", "source": "manual"}
        )
    assert res.status_code == 200
    assert save.call_args.args[0].external_id is None
    assert len(db.tables["sleep_periods"]) == 1  # a nap never replaces the night


# --- DELETE /sleep-periods/{id} --------------------------------------------------------------


def test_delete_sleep_period_requires_uuid(client):
    _use(_Db())
    assert client.delete("/v1/biometrics/sleep-periods/not-a-uuid").status_code == 422


def test_delete_sleep_period_404_for_missing_or_someone_elses(client):
    _use(_Db(sleep_periods=[{"id": PERIOD_ID, "athlete_id": "someone-else", "date": "2026-12-08"}]))
    with patch.object(biometrics_router, "process_and_save_biometrics") as save:
        res = client.delete(f"/v1/biometrics/sleep-periods/{PERIOD_ID}")
    assert res.status_code == 404
    save.assert_not_called()


def test_delete_sleep_period_rebuilds_the_day(client):
    db = _Db(
        sleep_periods=[{"id": PERIOD_ID, "athlete_id": "athlete-1", "date": "2026-12-08", "source": "manual"}],
        biometrics=[{
            "athlete_id": "athlete-1", "date": "2026-12-08", "sleep_duration_min": 960, "hrv_rmssd": 55,
            "metric_sources": {"sleep_duration_min": "manual", "hrv_rmssd": "garmin"},
        }],
    )
    _use(db)
    with patch.object(biometrics_router, "process_and_save_biometrics") as save:
        res = client.delete(f"/v1/biometrics/sleep-periods/{PERIOD_ID}")
    assert res.status_code == 200
    assert db.tables["sleep_periods"] == []
    bio = db.tables["biometrics"][0]
    # The stored night is cleared so it can't outrank what's left; HRV stays.
    assert bio["sleep_duration_min"] is None and bio["hrv_rmssd"] == 55
    assert bio["metric_sources"] == {"hrv_rmssd": "garmin"}
    payload = save.call_args.args[0]
    assert payload.date.isoformat() == "2026-12-08"


# --- model bounds ------------------------------------------------------------------------------


def test_vendor_out_of_range_values_become_none_not_errors():
    p = DailyBiometrics(
        date="2026-12-08", source="garmin", resting_hr=200, hrv_rmssd=0, spo2_pct=30,
        sleep_awake_pct=121, sleep_duration_min=50, weight_kg=80,
    )
    assert p.resting_hr is None and p.hrv_rmssd is None and p.spo2_pct is None
    assert p.sleep_awake_pct is None
    assert p.sleep_duration_min == 50 and p.weight_kg == 80


def test_vendor_reversed_sleep_window_is_dropped():
    p = DailyBiometrics(
        date="2026-12-08", source="whoop",
        sleep_bedtime=datetime(2026, 12, 8, 7, tzinfo=timezone.utc),
        sleep_wakeup=datetime(2026, 12, 8, 6, tzinfo=timezone.utc),
    )
    assert p.sleep_bedtime is None and p.sleep_wakeup is None


def test_client_model_is_strict():
    with pytest.raises(ValueError):
        ClientDailyBiometrics(date="2026-12-08", resting_hr=200)


def test_client_sleep_longer_than_a_day_is_rejected():
    from datetime import datetime, timezone

    import pytest
    from pydantic import ValidationError

    from app.models.biometrics import ClientDailyBiometrics

    with pytest.raises(ValidationError):
        ClientDailyBiometrics(
            date="2026-12-09",
            source="manual",
            sleep_bedtime=datetime(2026, 12, 6, 22, tzinfo=timezone.utc),
            sleep_wakeup=datetime(2026, 12, 9, 6, tzinfo=timezone.utc),
        )
    ok = ClientDailyBiometrics(
        date="2026-12-09",
        source="manual",
        sleep_bedtime=datetime(2026, 12, 8, 22, tzinfo=timezone.utc),
        sleep_wakeup=datetime(2026, 12, 9, 6, tzinfo=timezone.utc),
    )
    assert ok.sleep_wakeup is not None
