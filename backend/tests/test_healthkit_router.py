"""Apple Health (HealthKit) read-only sync: POST /v1/healthkit/connect and /v1/healthkit/sync,
the payload mapping, the health-data consent gate and /v1/sync/status."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.dependencies import get_admin_db, get_current_athlete, get_user_db
from app.main import app
from app.routers import healthkit
from app.services.token_crypto import decrypt_oauth_row

client = TestClient(app)
ATHLETE = "athlete-hk"


class _Tokens:
    """oauth_tokens fake: upsert / select by athlete + provider."""

    def __init__(self, rows=None):
        self.rows = list(rows or [])
        self.upserts: list[tuple[dict, str]] = []

    def table(self, name):
        assert name == "oauth_tokens"
        return _TokensQuery(self)


class _TokensQuery:
    def __init__(self, db):
        self.db, self.filters, self.op, self.payload = db, {}, "select", None

    def select(self, *_a, **_k):
        return self

    def eq(self, col, val):
        self.filters[col] = val
        return self

    def upsert(self, payload, on_conflict=None):
        self.op, self.payload = "upsert", payload
        self.db.upserts.append((payload, on_conflict))
        return self

    def execute(self):
        if self.op == "upsert":
            self.db.rows = [
                r for r in self.db.rows
                if not (r["athlete_id"] == self.payload["athlete_id"] and r["provider"] == self.payload["provider"])
            ] + [dict(self.payload)]
            return SimpleNamespace(data=[self.payload])
        hits = [r for r in self.db.rows if all(r.get(k) == v for k, v in self.filters.items())]
        return SimpleNamespace(data=hits)


def _override(admin_db, user_db=None):
    app.dependency_overrides[get_current_athlete] = lambda: ATHLETE
    app.dependency_overrides[get_admin_db] = lambda: admin_db
    app.dependency_overrides[get_user_db] = lambda: (user_db if user_db is not None else MagicMock())


@pytest.fixture(autouse=True)
def _teardown():
    yield
    app.dependency_overrides = {}


def _connected():
    return _Tokens([{"athlete_id": ATHLETE, "provider": "healthkit", "access_token": "x"}])


def _today() -> date:
    return datetime.now(timezone.utc).date()


# ---------------------------------------------------------------------------
# Mapping
# ---------------------------------------------------------------------------


def test_hk_sport_maps_activity_types():
    assert healthkit.hk_sport("Running") == "run"
    assert healthkit.hk_sport("Cycling") == "bike"
    assert healthkit.hk_sport("Swimming") == "swim"
    assert healthkit.hk_sport("TraditionalStrengthTraining") == "strength"
    assert healthkit.hk_sport("Yoga") == "mobility"
    assert healthkit.hk_sport("Walking") == "other"
    assert healthkit.hk_sport(None) == "other"


def test_day_to_biometrics_maps_sleep_hrv_and_resting_hr():
    d = _today()
    start = datetime.combine(d - timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=22)
    day = healthkit.HealthKitDay(
        date=d,
        resting_hr=51.4,
        hrv_ms=62.345,
        sleep=healthkit.HealthKitSleep(
            start=start, end=start + timedelta(hours=8), asleep_min=432, deep_min=72, rem_min=108, core_min=252
        ),
    )
    bio = healthkit.day_to_biometrics(day)
    assert bio is not None
    assert bio.source == "healthkit"
    assert bio.resting_hr == 51
    assert bio.hrv_rmssd == 62.3
    assert bio.sleep_bedtime == start and bio.sleep_wakeup == start + timedelta(hours=8)
    assert bio.sleep_duration_min == 432
    # 480 min in bed, 432 asleep -> 10% awake, so processing derives 432 asleep again.
    assert bio.sleep_awake_pct == 10.0
    assert (bio.sleep_deep_pct, bio.sleep_rem_pct, bio.sleep_light_pct) == (16.7, 25.0, 58.3)
    assert bio.external_id == f"healthkit_{d.isoformat()}"


def test_day_to_biometrics_unstaged_sleep_and_empty_day():
    d = _today()
    start = datetime(2026, 12, 1, 23, tzinfo=timezone.utc)
    bio = healthkit.day_to_biometrics(
        healthkit.HealthKitDay(date=d, sleep=healthkit.HealthKitSleep(start=start, end=start + timedelta(hours=7), asleep_min=420))
    )
    assert bio is not None and bio.sleep_deep_pct is None and bio.sleep_awake_pct == 0.0
    assert healthkit.day_to_biometrics(healthkit.HealthKitDay(date=d)) is None
    # An implausible value is dropped (vendor bounds), not a failed sync.
    assert healthkit.day_to_biometrics(healthkit.HealthKitDay(date=d, resting_hr=300)).resting_hr is None


def test_workout_to_payload():
    start = datetime(2026, 12, 30, 7, 0, tzinfo=timezone.utc)
    wp = healthkit.workout_to_payload(
        healthkit.HealthKitWorkout(
            uuid="ABC-123", activity_type="Running", start=start, duration_s=1800,
            distance_m=5000, calories=400, avg_hr=150, max_hr=175,
        )
    )
    assert wp.source == "healthkit" and wp.external_id == "ABC-123"
    assert wp.workout_type == "run"
    assert wp.start_time == start and wp.ended_at == start + timedelta(seconds=1800)
    assert (wp.duration_seconds, wp.distance_m, wp.average_hr, wp.max_hr) == (1800, 5000, 150, 175)


# ---------------------------------------------------------------------------
# POST /v1/healthkit/connect
# ---------------------------------------------------------------------------


def test_connect_requires_explainer_consent():
    db = _Tokens()
    _override(db)
    res = client.post("/v1/healthkit/connect", json={"consent": False})
    assert res.status_code == 400
    assert db.upserts == []


def test_connect_stores_marker_with_consent_and_status_reports_connected():
    db = _Tokens()
    _override(db)
    res = client.post("/v1/healthkit/connect", json={"consent": True})
    assert res.status_code == 200
    assert res.json()["connected"] is True
    payload, on_conflict = db.upserts[0]
    assert on_conflict == "athlete_id,provider"
    assert payload["provider"] == "healthkit" and payload["athlete_id"] == ATHLETE
    assert payload["consent_version"] == healthkit.HEALTHKIT_CONSENT_VERSION
    assert payload["consented_at"]
    # No credential exists: the marker token is stored encrypted like any other row.
    assert decrypt_oauth_row(dict(payload))["access_token"] == "healthkit-on-device"

    user_db = MagicMock()
    user_db.table.return_value.select.return_value.eq.return_value.execute.return_value = SimpleNamespace(
        data=[{"provider": "healthkit"}]
    )
    app.dependency_overrides[get_user_db] = lambda: user_db
    status = client.get("/v1/sync/status").json()["integrations"]
    assert status["healthkit"]["connected"] is True


@pytest.mark.real_consents
def test_connect_and_sync_need_health_data_consent(monkeypatch):
    from app.services import consents as consent_service
    from tests.conftest import consented_adult_state

    state = consented_adult_state()
    state.active.pop("health_data")
    monkeypatch.setattr(consent_service, "load_consent_state", lambda db, athlete_id: state)
    db = _connected()
    _override(db)
    for path, body in (("/v1/healthkit/connect", {"consent": True}), ("/v1/healthkit/sync", {})):
        res = client.post(path, json=body)
        assert res.status_code == 403, path
        assert res.json()["detail"]["code"] == "consent_required"
        assert "health_data" in res.json()["detail"]["missing"]
    assert db.upserts == []


# ---------------------------------------------------------------------------
# POST /v1/healthkit/sync
# ---------------------------------------------------------------------------


def test_sync_refused_when_not_connected():
    _override(_Tokens())
    with patch("app.services.processing.process_and_save_workout", new=AsyncMock()) as save:
        res = client.post("/v1/healthkit/sync", json={"days": [], "workouts": []})
    assert res.status_code == 409
    save.assert_not_called()


def test_sync_saves_days_workouts_and_weigh_ins_with_healthkit_source():
    d = _today()
    start = datetime.combine(d, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=6)
    old = d - timedelta(days=60)
    user_db = MagicMock()
    _override(_connected(), user_db)
    saved_bios: list = []
    with patch("app.services.processing.process_and_save_workout", new=AsyncMock(return_value="w1")) as save_workout, \
         patch("app.services.processing.process_and_save_biometrics", side_effect=lambda bio, aid, db, **kw: saved_bios.append((bio, kw))), \
         patch("app.services.processing.recalculate_tss_history") as recalc, \
         patch("app.services.weight.refresh_daily_weight") as refresh_weight, \
         patch("app.routers.healthkit.invalidate_athlete_caches", new=AsyncMock()):
        res = client.post(
            "/v1/healthkit/sync",
            json={
                "days": [
                    {"date": d.isoformat(), "resting_hr": 50, "hrv_ms": 70},
                    {"date": (d - timedelta(days=1)).isoformat(), "resting_hr": 52},
                    {"date": (d - timedelta(days=2)).isoformat()},  # nothing in it: skipped
                    {"date": old.isoformat(), "resting_hr": 55},  # outside the window: skipped
                ],
                "workouts": [
                    {"uuid": "U1", "activity_type": "Cycling", "start": start.isoformat(), "duration_s": 3600, "distance_m": 30000},
                    {"uuid": "U2", "activity_type": "Running", "start": start.isoformat(), "duration_s": 0},  # empty: skipped
                ],
                "weigh_ins": [
                    {"date": d.isoformat(), "measured_at": start.isoformat(), "weight_kg": 70.456},
                    {"date": d.isoformat(), "measured_at": start.isoformat(), "weight_kg": 5},  # implausible: skipped
                ],
            },
        )
    assert res.status_code == 200, res.text
    assert res.json() == {"status": "success", "provider": "healthkit", "days": 2, "workouts": 1, "weigh_ins": 1}

    # Workouts: through the shared save path (dedupe / merge priority), TSS history once.
    (wp, aid, db), kwargs = save_workout.call_args
    assert aid == ATHLETE and db is user_db and kwargs == {"skip_tss_recalc": True}
    assert wp.source == "healthkit" and wp.external_id == "U1" and wp.workout_type == "bike"
    recalc.assert_called_once()

    # Days: oldest first, source healthkit, only the newest propagates forward.
    assert [b.date for b, _ in saved_bios] == [d - timedelta(days=1), d]
    assert all(b.source == "healthkit" for b, _ in saved_bios)
    assert [kw["propagate_forward"] for _, kw in saved_bios] == [False, True]

    # Weigh-ins: upserted as healthkit readings, then the day's weight refreshed.
    upsert = user_db.table.return_value.upsert
    rows, = upsert.call_args.args
    assert upsert.call_args.kwargs == {"on_conflict": "athlete_id,source,external_id"}
    assert len(rows) == 1 and rows[0]["source"] == "healthkit" and rows[0]["weight_kg"] == 70.46
    assert rows[0]["external_id"].startswith("hk:")
    refresh_weight.assert_called_once_with(user_db, ATHLETE, d)


def test_parse_items_drops_bad_fields_and_items_instead_of_failing():
    d = _today().isoformat()
    days = healthkit.parse_items(
        healthkit.HealthKitDay,
        [
            {"date": d, "resting_hr": 50, "sleep": {"start": "x", "end": "y", "asleep_min": 5000}},  # bad sleep dropped
            {"date": "not-a-date", "resting_hr": 50},  # bad required field: item dropped
            "junk",
        ],
    )
    assert len(days) == 1 and days[0].resting_hr == 50 and days[0].sleep is None
    workouts = healthkit.parse_items(
        healthkit.HealthKitWorkout,
        [{"uuid": "U", "start": "2026-12-30T07:00:00Z", "duration_s": 60, "avg_hr": 400}],
    )
    assert workouts[0].avg_hr is None and workouts[0].duration_s == 60


def test_sync_keeps_going_with_duplicates_and_bad_items():
    """A 422 would leave the app resending the same window forever: bad items are dropped."""
    d = _today()
    _override(_connected())
    saved: list = []
    with patch("app.services.processing.process_and_save_biometrics", side_effect=lambda bio, aid, db, **kw: saved.append(bio)), \
         patch("app.routers.healthkit.invalidate_athlete_caches", new=AsyncMock()):
        res = client.post(
            "/v1/healthkit/sync",
            json={
                "days": [
                    {"date": d.isoformat(), "resting_hr": 50},
                    {"date": d.isoformat(), "resting_hr": 49},  # same date again: last wins
                    {"date": "garbage"},
                ]
                + [{"date": (d - timedelta(days=i)).isoformat(), "resting_hr": 55} for i in range(1, 40)],
                "workouts": [{"uuid": "U", "start": "nope", "duration_s": 60}],
                "weigh_ins": [{"date": d.isoformat(), "measured_at": "nope", "weight_kg": 70}],
            },
        )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["workouts"] == 0 and body["weigh_ins"] == 0
    assert body["days"] == healthkit.MAX_DAYS  # newest 31 of the in-window days
    assert saved[-1].date == d and saved[-1].resting_hr == 49
    # Request-size cap only for absurd payloads.
    res = client.post("/v1/healthkit/sync", json={"days": [{"date": d.isoformat()}] * 1001})
    assert res.status_code == 422


def test_sync_failure_is_a_500_not_lost():
    d = _today()
    _override(_connected())
    with patch("app.services.processing.process_and_save_biometrics", side_effect=RuntimeError("db down")):
        res = client.post("/v1/healthkit/sync", json={"days": [{"date": d.isoformat(), "resting_hr": 50}]})
    assert res.status_code == 500


def test_router_never_writes_to_healthkit():
    """Read-only: no route accepts data to send back to Apple Health."""
    paths = {r.path for r in healthkit.router.routes}
    assert paths == {"/v1/healthkit/connect", "/v1/healthkit/sync"}
