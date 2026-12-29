"""Strength / mobility planned TSS comes from the athlete's own history (median TSS per hour),
14 TSS/h without enough of it, and is threaded through every place a plan's TSS is computed."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.services import planned_tss_rates as rates
from app.services.coach_tools import consistent_plan_fields, planned_tss


class _WorkoutsDB:
    """Fake db: the workouts query returns `rows`; counts the queries."""

    def __init__(self, rows=None, fail=False):
        self.rows = rows or []
        self.fail = fail
        self.queries = 0
        self.filters: list[tuple] = []

    def table(self, name):
        assert name == "workouts"
        return self

    def select(self, *a, **k):
        return self

    def eq(self, *a):
        self.filters.append(("eq", *a))
        return self

    def in_(self, *a):
        self.filters.append(("in", *a))
        return self

    def gte(self, *a):
        self.filters.append(("gte", *a))
        return self

    def gt(self, *a):
        self.filters.append(("gt", *a))
        return self

    def execute(self):
        self.queries += 1
        if self.fail:
            raise RuntimeError("db down")
        return SimpleNamespace(data=self.rows)


def _w(sport, tss, minutes):
    return {"sport": sport, "tss": tss, "duration_seconds": int(minutes * 60), "started_at": "2026-11-01T10:00:00Z"}


def test_median_of_tss_per_hour():
    rows = [_w("strength", 10, 60), _w("strength", 30, 60), _w("strength", 20, 60), _w("strength", 15, 30)]
    # 10, 30, 20, 30 per hour -> median 25
    assert rates.median_tss_per_hour(rows) == 25.0


def test_too_little_history_is_none():
    assert rates.median_tss_per_hour([_w("strength", 20, 60), _w("strength", 25, 60)]) is None
    # Zero TSS and sub-10-minute sessions don't count
    rows = [_w("strength", 20, 60), _w("strength", 25, 60), _w("strength", 0, 60), _w("strength", 5, 9)]
    assert rates.median_tss_per_hour(rows) is None


def test_rates_per_sport_with_fallback():
    db = _WorkoutsDB([_w("strength", 20, 60), _w("strength", 24, 60), _w("strength", 11, 30), _w("mobility", 8, 60)])
    before = datetime.now(timezone.utc)
    out = rates.gym_rates(db, "a1")
    after = datetime.now(timezone.utc)
    assert out == {"strength": 22.0, "mobility": rates.DEFAULT_GYM_TSS_PER_HOUR}
    assert rates.gym_tss_per_hour(db, "a1", "strength") == 22.0
    assert rates.gym_tss_per_hour(db, "a1", "Mobility") == 14.0
    # Scoped to the athlete, both gym sports, the last 180 days, sessions that count
    assert ("eq", "athlete_id", "a1") in db.filters
    assert ("in", "sport", ["strength", "mobility"]) in db.filters
    # The cutoff is taken in UTC, so compare instants rather than the local date.today(),
    # which is a day ahead of UTC's in US evenings.
    since = datetime.fromisoformat(next(f[2] for f in db.filters if f[:2] == ("gte", "started_at")))
    window = timedelta(days=rates.HISTORY_DAYS)
    assert before - window <= since <= after - window


def test_cached_one_query_for_many_reads():
    db = _WorkoutsDB([_w("strength", 20, 60)] * 3)
    for _ in range(5):
        rates.gym_tss_per_hour(db, "a1", "strength")
        rates.gym_tss_per_hour(db, "a1", "mobility")
    assert db.queries == 1
    # Another athlete is its own entry
    rates.gym_tss_per_hour(db, "a2", "strength")
    assert db.queries == 2


def test_cache_expires(monkeypatch):
    db = _WorkoutsDB([_w("strength", 20, 60)] * 3)
    t = [1000.0]
    monkeypatch.setattr(rates.time, "monotonic", lambda: t[0])
    rates.gym_rates(db, "a1")
    t[0] += rates.CACHE_SECONDS - 1
    rates.gym_rates(db, "a1")
    assert db.queries == 1
    t[0] += 2
    rates.gym_rates(db, "a1")
    assert db.queries == 2


def test_query_failure_falls_back_and_is_not_cached():
    db = _WorkoutsDB(fail=True)
    assert rates.gym_tss_per_hour(db, "a1", "strength") == 14.0
    db.fail = False
    db.rows = [_w("strength", 30, 60)] * 3
    assert rates.gym_tss_per_hour(db, "a1", "strength") == 30.0


def test_no_lookup_for_other_sports():
    db = _WorkoutsDB()
    assert rates.gym_rate_for(db, "a1", "bike") is None
    assert rates.gym_rate_for(db, "a1", "run") is None
    assert db.queries == 0
    assert rates.gym_rate_for(db, "a1", "strength") == 14.0
    assert db.queries == 1


def test_planned_tss_uses_the_rate():
    assert planned_tss([], 60, "Recovery", "strength") == 14.0
    assert planned_tss([], 45, "Recovery", "strength", 20.0) == 15.0
    assert planned_tss([], 60, "Recovery", "bike", 20.0) == round(0.55**2 * 100, 1)
    assert consistent_plan_fields([], 60, "Endurance", "strength", 25.0) == (60, 25)


# --- Callers -----------------------------------------------------------------------------


def test_plan_read_uses_the_athletes_rate():
    from app.routers.training_plans import _to_workout_row

    db = _WorkoutsDB([_w("strength", 25, 60)] * 3)
    row = {
        "id": "p1", "planned_date": "2026-12-10", "sport": "strength", "title": "Lift",
        "duration_min": 60, "target_tss": 18, "primary_zone": "Recovery",
        "structure": [{"name": "Strength", "duration_minutes": 60, "target_hr_zone": 1}], "status": "planned",
    }
    assert _to_workout_row(row, db, "a1")["projected_tss"] == 25
    assert _to_workout_row(row)["projected_tss"] == 14  # no db: the default
    bike = {**row, "sport": "bike", "primary_zone": "Endurance", "structure": []}
    db2 = _WorkoutsDB()
    _to_workout_row(bike, db2, "a1")
    assert db2.queries == 0


def test_plan_list_queries_history_once(monkeypatch):
    from app.routers import training_plans

    db = _WorkoutsDB([_w("strength", 25, 60)] * 3)
    row = {
        "id": "p1", "planned_date": "2026-12-10", "sport": "strength", "title": "Lift",
        "duration_min": 60, "primary_zone": "Recovery", "structure": [], "status": "planned",
    }
    out = training_plans._with_linked_workouts(db, "a1", [dict(row, id=f"p{i}") for i in range(10)])
    assert [o["projected_tss"] for o in out] == [25] * 10
    assert db.queries == 1


def test_create_and_update_routes_pass_the_rate(monkeypatch):
    from app.routers import training_plans

    calls = []

    def fake_rate(db, athlete_id, sport):
        calls.append((athlete_id, sport))
        return 30.0 if sport == "strength" else None

    monkeypatch.setattr(training_plans, "gym_rate_for", fake_rate)
    payload = training_plans.WorkoutPayload(
        date="2026-12-10", title="Lift", sport="strength", primary_zone="Recovery",
        duration_minutes=60, projected_tss=99, structure=[{"name": "Strength", "duration_minutes": 60, "target_hr_zone": 1}],
    )

    saved = {}
    db = MagicMock()

    def _insert(p):
        saved.update(p)
        chain = MagicMock()
        chain.execute.return_value = SimpleNamespace(data=[{**p, "id": "p1"}])
        return chain

    db.table.return_value.insert.side_effect = _insert
    out = training_plans.create_training_plan(payload, athlete_id="a1", db=db)
    assert saved["target_tss"] == 30
    assert out["projected_tss"] == 30

    def _update(p):
        saved.update(p)
        chain = MagicMock()
        chain.eq.return_value.eq.return_value.execute.return_value = SimpleNamespace(data=[{**p, "id": "p1"}])
        return chain

    db.table.return_value.update.side_effect = _update
    db.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value = (
        SimpleNamespace(data=[{}])
    )
    saved.clear()
    payload.duration_minutes = 90
    payload.structure[0].duration_minutes = 90
    training_plans.update_training_plan("p1", payload, athlete_id="a1", db=db)
    assert saved["target_tss"] == 45
    assert all(c == ("a1", "strength") for c in calls)


def test_coach_update_passes_the_rate(monkeypatch):
    from app.services import coach_workout_data as cwd

    monkeypatch.setattr(rates, "gym_rate_for", lambda db, aid, sport: 20.0 if sport == "strength" else None)
    row = {
        "id": "p1", "planned_date": "2026-12-10", "sport": "strength", "title": "Lift", "duration_min": 60,
        "primary_zone": "Recovery", "structure": [{"name": "Strength", "duration_minutes": 60, "target_hr_zone": 1}],
        "status": "planned",
    }
    db = MagicMock()
    db.table.return_value.select.return_value.eq.return_value.eq.return_value.maybe_single.return_value.execute.return_value = (
        SimpleNamespace(data=row)
    )
    saved = {}

    def _update(p):
        saved.update(p)
        chain = MagicMock()
        chain.eq.return_value.eq.return_value.execute.return_value = SimpleNamespace(data=[{**row, **p}])
        return chain

    db.table.return_value.update.side_effect = _update
    out = cwd.update_planned_workout_sync(db, "a1", {"plan_id": "p1", "duration_minutes": 90})
    assert out["status"] == "updated"
    assert saved["target_tss"] == 30  # 1.5 h x 20


def test_coach_schedule_passes_the_rate(monkeypatch):
    from app.services import coach_tools

    seen = []

    def fake_rate(db, aid, sport):
        seen.append(sport)
        return 24.0 if sport in ("strength", "mobility") else None

    monkeypatch.setattr(coach_tools, "gym_rate_for", fake_rate)
    from tests.test_coach_tools import MockCoachDB

    db = MockCoachDB()
    out = coach_tools.handle_schedule_workout(
        {"duration_minutes": 30, "focus_zone": "Recovery", "date": (date.today() + timedelta(days=2)).isoformat(), "sport": "gym"},
        athlete_id="ath-1",
        db=db,  # type: ignore[arg-type]
    )
    assert "error" not in out
    assert seen == ["strength"]
    assert out["target_tss_estimate"] == pytest.approx(12.0)
    assert db.inserts[0][1]["target_tss"] == 12


def test_profile_exposes_the_rates_cached_or_not():
    from unittest.mock import AsyncMock, patch

    from fastapi.testclient import TestClient

    from app.main import app
    from app.routers import athlete as athlete_router
    from tests.test_athlete_router import _AthleteDb, _override, _teardown

    fake = {"strength": 21.5, "mobility": 14.0}
    for cached in ({"display_name": "Ada"}, None):
        db = _AthleteDb({"athletes": {"rows": {"id": "athlete-1"}}, "biometrics": {"rows": []}})
        db.table("athletes")._rows = {"id": "athlete-1"}
        _override(db)
        stored: list[dict] = []

        async def _cache_set(key, data):
            stored.append(dict(data))  # as serialized at the time

        with patch.object(athlete_router, "_cache_get", AsyncMock(return_value=cached)), patch.object(
            athlete_router, "_cache_set", _cache_set
        ), patch.object(athlete_router, "gym_rates", lambda db, aid: fake):
            try:
                with TestClient(app) as client:
                    res = client.get("/v1/athlete/profile")
            finally:
                _teardown()
        assert res.status_code == 200
        assert res.json()["gym_tss_per_hour"] == fake
        if cached is None:
            # Not stored in the profile cache (it has its own)
            assert stored and "gym_tss_per_hour" not in stored[0]
