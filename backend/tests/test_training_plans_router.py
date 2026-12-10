from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.dependencies import get_current_athlete, get_current_user_tier, get_user_db
from app.main import app
from app.routers.training_plans import _to_workout_row


def test_to_workout_row_only_done_status_is_completed():
    row = {"id": "1", "planned_date": "2026-05-20", "status": "done"}
    assert _to_workout_row(row)["completed"] is True

    # An edited or moved session is not a completed one.
    row2 = {"id": "2", "planned_date": "2026-05-20", "status": "modified"}
    assert _to_workout_row(row2)["completed"] is False

    row3 = {"id": "3", "planned_date": "2026-05-20", "status": "planned"}
    assert _to_workout_row(row3)["completed"] is False


def test_to_workout_row_applies_defaults_for_missing_fields():
    row = {"id": "1", "planned_date": None}
    mapped = _to_workout_row(row)
    assert mapped["date"] == ""
    assert mapped["title"] == ""
    assert mapped["primary_zone"] == "Endurance"
    assert mapped["duration_minutes"] == 0
    assert mapped["structure"] == []


class _PlanQuery:
    def __init__(self, rows=None):
        self._rows = rows if rows is not None else []
        self.fail = False
        self.deleted = None

    def select(self, *_a, **_k):
        return self

    def eq(self, *_a, **_k):
        return self

    def gte(self, *_a, **_k):
        return self

    def lte(self, *_a, **_k):
        return self

    def limit(self, *_a, **_k):
        return self

    def limit(self, *_a, **_k):
        return self

    def order(self, *_a, **_k):
        return self

    def insert(self, payload):
        self._rows = [{**payload, "id": "new-1"}]
        return self

    def update(self, payload):
        if self._rows:
            self._rows = [{**self._rows[0], **payload}]
        return self

    def delete(self):
        self.deleted = list(self._rows)
        return self

    def execute(self):
        if self.fail:
            raise RuntimeError("db exploded")
        return SimpleNamespace(data=self._rows)


class _PlanDb:
    def __init__(self, rows=None):
        self.query = _PlanQuery(rows)

    def table(self, name):
        assert name == "training_plans"
        return self.query


def _override(db, tier="premium"):
    app.dependency_overrides[get_current_athlete] = lambda: "athlete-1"
    app.dependency_overrides[get_user_db] = lambda: db
    app.dependency_overrides[get_current_user_tier] = lambda: tier


def _teardown():
    app.dependency_overrides = {}


def test_get_training_plans_maps_rows():
    rows = [{"id": "1", "planned_date": "2026-05-20", "sport": "cycling", "status": "planned"}]
    _override(_PlanDb(rows))
    try:
        with TestClient(app) as client:
            res = client.get("/v1/training-plans")
    finally:
        _teardown()

    assert res.status_code == 200
    body = res.json()
    assert body[0]["sport"] == "bike"


def test_get_training_plans_returns_500_on_query_failure():
    db = _PlanDb([])
    db.query.fail = True
    _override(db)
    try:
        with TestClient(app) as client:
            res = client.get("/v1/training-plans")
    finally:
        _teardown()

    assert res.status_code == 500


def test_create_training_plan_inserts_and_returns_mapped_row():
    _override(_PlanDb())
    try:
        with TestClient(app) as client:
            res = client.post(
                "/v1/training-plans",
                json={
                    "date": "2026-05-20",
                    "title": "Threshold intervals",
                    "sport": "run",
                    "primary_zone": "Threshold",
                    "duration_minutes": 60,
                    "projected_tss": 80,
                },
            )
    finally:
        _teardown()

    assert res.status_code == 200
    assert res.json()["id"] == "new-1"


def test_create_training_plan_returns_500_on_failure():
    db = _PlanDb()
    db.query.fail = True
    _override(db)
    try:
        with TestClient(app) as client:
            res = client.post(
                "/v1/training-plans",
                json={
                    "date": "2026-05-20",
                    "title": "X",
                    "sport": "run",
                    "primary_zone": "Endurance",
                    "duration_minutes": 30,
                    "projected_tss": 20,
                },
            )
    finally:
        _teardown()

    assert res.status_code == 500


def test_update_training_plan_returns_404_when_missing():
    _override(_PlanDb(rows=[]))
    try:
        with TestClient(app) as client:
            res = client.put(
                "/v1/training-plans/55555555-5555-4555-8555-555555555555",
                json={
                    "date": "2026-05-20",
                    "title": "X",
                    "sport": "run",
                    "primary_zone": "Endurance",
                    "duration_minutes": 30,
                    "projected_tss": 20,
                },
            )
    finally:
        _teardown()

    assert res.status_code == 404


def test_update_training_plan_returns_mapped_row_on_success():
    db = _PlanDb(rows=[{"id": "44444444-4444-4444-8444-444444444444", "planned_date": "2026-05-20"}])
    _override(db)
    try:
        with TestClient(app) as client:
            res = client.put(
                "/v1/training-plans/44444444-4444-4444-8444-444444444444",
                json={
                    "date": "2026-05-21",
                    "title": "Updated",
                    "sport": "swim",
                    "primary_zone": "Endurance",
                    "duration_minutes": 45,
                    "projected_tss": 30,
                    "completed": True,
                },
            )
    finally:
        _teardown()

    assert res.status_code == 200
    body = res.json()
    assert body["id"] == "44444444-4444-4444-8444-444444444444"
    assert body["completed"] is True


def test_delete_training_plan_returns_404_when_nothing_deleted():
    _override(_PlanDb(rows=[]))
    try:
        with TestClient(app) as client:
            res = client.delete("/v1/training-plans/55555555-5555-4555-8555-555555555555")
    finally:
        _teardown()

    assert res.status_code == 404


def test_delete_training_plan_success():
    _override(_PlanDb(rows=[{"id": "44444444-4444-4444-8444-444444444444"}]))
    try:
        with TestClient(app) as client:
            res = client.delete("/v1/training-plans/44444444-4444-4444-8444-444444444444")
    finally:
        _teardown()

    assert res.status_code == 200
    assert res.json() == {"status": "success", "id": "44444444-4444-4444-8444-444444444444"}


def test_delete_training_plans_requires_date_range():
    _override(_PlanDb(rows=[]))
    try:
        with TestClient(app) as client:
            res = client.delete("/v1/training-plans")
    finally:
        _teardown()

    assert res.status_code == 400


def test_delete_training_plans_returns_deleted_count():
    _override(_PlanDb(rows=[{"id": "1"}, {"id": "2"}]))
    try:
        with TestClient(app) as client:
            res = client.delete(
                "/v1/training-plans",
                params={"start_date": "2026-05-01", "end_date": "2026-05-31"},
            )
    finally:
        _teardown()

    assert res.status_code == 200
    assert res.json() == {"status": "success", "deleted": 2}


def test_delete_training_plans_returns_500_on_failure():
    db = _PlanDb(rows=[])
    db.query.fail = True
    _override(db)
    try:
        with TestClient(app) as client:
            res = client.delete("/v1/training-plans", params={"start_date": "2026-05-01"})
    finally:
        _teardown()

    assert res.status_code == 500


# ---------------------------------------------------------------------------
# Training plans are premium: every route, reads included, refuses free accounts and
# expired trials with the same 403 the app's isPremiumRequired() recognises
# ---------------------------------------------------------------------------

from unittest.mock import patch

import pytest

from app import dependencies

_P = "00000000-0000-0000-0000-000000000001"
_W = "00000000-0000-0000-0000-000000000002"
_PREMIUM_DETAIL = "Premium membership required for Training Plan."

_ALL_ROUTES = [
    ("GET", "/v1/training-plans", None),
    ("GET", f"/v1/training-plans/{_P}/candidates", None),
    ("GET", f"/v1/workouts/{_W}/plan-link", None),
    ("GET", "/v1/plan", None),
    ("POST", "/v1/training-plans", {"date": "2026-12-08", "sport": "run", "title": "Easy run"}),
    ("PUT", "/v1/training-plans/p1", {"date": "2026-12-08", "sport": "run", "title": "Easy run"}),
    ("DELETE", "/v1/training-plans/p1", None),
    ("DELETE", "/v1/training-plans?start_date=2026-12-01&end_date=2026-12-31", None),
    ("POST", f"/v1/training-plans/{_P}/link", {"workout_id": _W}),
    ("DELETE", f"/v1/training-plans/{_P}/link", None),
    ("POST", f"/v1/training-plans/{_P}/dismiss", {"workout_id": _W}),
]


@pytest.mark.parametrize("method,path,body", _ALL_ROUTES)
def test_plan_routes_need_premium(method, path, body):
    db = _PlanDb()
    _override(db, tier="free")
    try:
        with TestClient(app) as client:
            res = client.request(method, path, json=body)
    finally:
        _teardown()
    assert res.status_code == 403
    assert res.json()["detail"] == _PREMIUM_DETAIL
    assert db.query.deleted is None  # nothing touched


def test_every_training_plans_route_is_gated():
    """A route added to the router later can't be left open: the gate is router-wide."""
    from app.routers import training_plans

    for route in training_plans.router.routes:
        deps = [d.call for d in route.dependant.dependencies]
        assert training_plans.require_plan_premium in deps, route.path


@pytest.mark.parametrize("tier", ["trial", "premium"])
def test_plan_reads_open_for_trial_and_premium(tier):
    _override(_PlanDb([]), tier=tier)
    try:
        with TestClient(app) as client:
            res = client.get("/v1/training-plans")
    finally:
        _teardown()
    assert res.status_code == 200
    assert res.json() == []


@pytest.mark.parametrize("tier", ["trial", "premium"])
def test_candidates_and_plan_link_open_for_trial_and_premium(tier):
    _override(_PlanDb(), tier=tier)
    try:
        with patch("app.services.plan_matching.candidates_for_plan", return_value={"candidates": []}) as cp, patch(
            "app.services.plan_matching.candidates_for_workout", return_value={"linked": None, "candidates": []}
        ) as cw, TestClient(app) as client:
            a = client.get(f"/v1/training-plans/{_P}/candidates")
            b = client.get(f"/v1/workouts/{_W}/plan-link")
    finally:
        _teardown()
    assert a.status_code == 200 and a.json() == {"candidates": []}
    assert b.status_code == 200 and b.json() == {"linked": None, "candidates": []}
    cp.assert_called_once()
    cw.assert_called_once()


@pytest.mark.parametrize("tier", ["trial", "premium"])
def test_trial_and_premium_can_write_plans(tier):
    _override(_PlanDb(), tier=tier)
    try:
        with TestClient(app) as client:
            res = client.post(
                "/v1/training-plans",
                json={"date": "2026-12-08", "sport": "run", "title": "Easy run", "primary_zone": "Endurance",
                      "duration_minutes": 45, "projected_tss": 40},
            )
    finally:
        _teardown()
    assert res.status_code == 200


def _expired_trial_user():
    return SimpleNamespace(
        user=SimpleNamespace(
            id="u-expired-plan",
            created_at="2020-01-01T00:00:00Z",
            app_metadata={"tier": "trial", "trial_ends_at": "2020-01-15T00:00:00Z"},
        )
    )


def _active_trial_user():
    return SimpleNamespace(
        user=SimpleNamespace(
            id="u-active-plan",
            created_at="2026-12-01T00:00:00Z",
            app_metadata={"tier": "trial", "trial_ends_at": "2999-01-01T00:00:00Z"},
        )
    )


@pytest.mark.parametrize(
    "path",
    ["/v1/training-plans", f"/v1/training-plans/{_P}/candidates", f"/v1/workouts/{_W}/plan-link"],
)
def test_expired_trial_is_refused_plan_reads(path):
    """Through the real tier lookup: a trial past trial_ends_at is free on this request."""
    app.dependency_overrides[get_current_athlete] = lambda: "athlete-1"
    app.dependency_overrides[get_user_db] = lambda: _PlanDb([])
    try:
        with patch.object(dependencies, "_auth_get_user", return_value=_expired_trial_user()), patch(
            "app.services.background.spawn", side_effect=lambda coro: coro.close()
        ), TestClient(app) as client:
            res = client.get(path, headers={"Authorization": "Bearer x.y.z"})
    finally:
        _teardown()
    assert res.status_code == 403
    assert res.json()["detail"] == _PREMIUM_DETAIL


def test_active_trial_reads_plans_through_real_tier_lookup():
    app.dependency_overrides[get_current_athlete] = lambda: "athlete-1"
    app.dependency_overrides[get_user_db] = lambda: _PlanDb([])
    try:
        with patch.object(dependencies, "_auth_get_user", return_value=_active_trial_user()), TestClient(app) as client:
            res = client.get("/v1/training-plans", headers={"Authorization": "Bearer x.y.z"})
    finally:
        _teardown()
    assert res.status_code == 200
