"""Non-UUID ids are a 422 (they were 500s from Postgres' uuid cast), and a planned session's
date must be a real day."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.dependencies import (
    get_current_athlete,
    get_current_gemini_analysis_model,
    get_current_user_tier,
    get_user_db,
)
from app.main import app
from app.routers.training_plans import WorkoutPayload


class _NoDb:
    def table(self, name):  # any query here means the id got past validation
        raise AssertionError(f"unexpected query on {name}")


@pytest.fixture
def client():
    app.dependency_overrides[get_current_athlete] = lambda: "athlete-1"
    app.dependency_overrides[get_current_user_tier] = lambda: "premium"
    app.dependency_overrides[get_current_gemini_analysis_model] = lambda: "m"
    app.dependency_overrides[get_user_db] = lambda: _NoDb()
    try:
        with TestClient(app) as c:
            yield c
    finally:
        app.dependency_overrides = {}


PLAN = {"date": "2026-12-08", "title": "X", "sport": "run", "primary_zone": "Endurance",
        "duration_minutes": 30, "projected_tss": 20}


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("PUT", "/v1/training-plans/p1", PLAN),
        ("DELETE", "/v1/training-plans/p1", None),
        ("PATCH", "/v1/workouts/w1", {"title": "x"}),
        ("GET", "/v1/analysis/workout/w1", None),
        ("DELETE", "/v1/weight/w1", None),
        ("POST", "/v1/weight/w1/restore", None),
    ],
)
def test_non_uuid_ids_are_422(client, method, path, body):
    res = client.request(method, path, json=body)
    assert res.status_code == 422, res.text


def test_plan_date_must_be_a_calendar_day():
    assert WorkoutPayload(**PLAN).date.isoformat() == "2026-12-08"
    with pytest.raises(ValueError):
        WorkoutPayload(**{**PLAN, "date": "next tuesday"})
    with pytest.raises(ValueError):
        WorkoutPayload(**{**PLAN, "date": "2026-02-30"})

