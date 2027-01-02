"""Garmin brand attribution: the recording device reaches the app ("Garmin [device]").
Recording the device on the connection is covered in test_garmin_official_ingest.py."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from app.services import garmin_official_ingest as ingest

def test_device_name_of_treats_unknown_as_none():
    assert ingest.device_name_of({"deviceName": " Forerunner 965 "}) == "Forerunner 965"
    assert ingest.device_name_of({"deviceName": "unknown"}) is None
    assert ingest.device_name_of({"deviceName": "UNKNOWN"}) is None
    assert ingest.device_name_of({}) is None


def test_workout_list_exposes_device_name_and_hides_unknown(monkeypatch):
    from fastapi.testclient import TestClient

    from app.dependencies import get_current_athlete, get_user_db
    from app.main import app
    from app.routers import workouts as workouts_router

    assert "device_name" in workouts_router._WORKOUT_LIST_COLUMNS
    db = MagicMock()
    rows = [
        {"id": "1", "source": "garmin", "started_at": "2025-12-29T09:20:00+00:00", "device_name": "Forerunner 965"},
        {"id": "2", "source": "garmin", "started_at": "2025-12-28T09:20:00+00:00", "device_name": "unknown"},
        {"id": "3", "source": "strava", "started_at": "2025-12-27T09:20:00+00:00", "device_name": None},
    ]
    db.table.return_value.select.return_value.eq.return_value.order.return_value.limit.return_value.execute.return_value = (
        SimpleNamespace(data=rows)
    )
    monkeypatch.setattr(workouts_router, "get_cached_sync", lambda *a: None)
    monkeypatch.setattr(workouts_router, "set_cached_sync", lambda *a: None)
    app.dependency_overrides[get_current_athlete] = lambda: "ath-1"
    app.dependency_overrides[get_user_db] = lambda: db
    try:
        res = TestClient(app).get("/v1/workouts?limit=5")
    finally:
        app.dependency_overrides.clear()
    assert [w["device_name"] for w in res.json()] == ["Forerunner 965", None, None]


