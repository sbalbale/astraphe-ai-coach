"""Garmin brand attribution: the recording device reaches the app ("Garmin [device]")."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from app.services import garmin_official
from app.services import garmin_official_ingest as ingest

SUMMARY = {
    "userId": "gu-1",
    "summaryId": "123",
    "activityId": 123,
    "activityType": "RUNNING",
    "startTimeInSeconds": 1_767_000_000,
    "durationInSeconds": 1800,
    "deviceName": "Forerunner 965",
}


def test_device_name_of_treats_unknown_as_none():
    assert ingest.device_name_of({"deviceName": " Forerunner 965 "}) == "Forerunner 965"
    assert ingest.device_name_of({"deviceName": "unknown"}) is None
    assert ingest.device_name_of({"deviceName": "UNKNOWN"}) is None
    assert ingest.device_name_of({}) is None


def _run_save(saver, entry):
    db = MagicMock()
    with patch.object(ingest, "process_and_save_workout", AsyncMock(return_value="w-1")), \
         patch.object(ingest, "_set_device_name") as set_name, \
         patch.object(garmin_official, "record_device_model") as record:
        asyncio.run(saver(db, "ath-1", entry, {}))
    return set_name, record


def test_save_activity_records_device_on_workout_and_connection():
    set_name, record = _run_save(ingest.save_activity, dict(SUMMARY))
    set_name.assert_called_once()
    assert set_name.call_args.args[2] == "Forerunner 965"
    record.assert_called_once()
    assert record.call_args.args[1:] == ("gu-1", "Forerunner 965")


def test_save_activity_details_records_device():
    detail = {"userId": "gu-1", "summaryId": "123", "activityId": 123, "summary": {k: v for k, v in SUMMARY.items() if k != "userId"}}
    _, record = _run_save(ingest.save_activity_details, detail)
    record.assert_called_once()
    assert record.call_args.args[1:] == ("gu-1", "Forerunner 965")


def test_manual_activity_records_no_device():
    set_name, record = _run_save(ingest.save_activity, {**SUMMARY, "deviceName": "unknown"})
    assert set_name.call_args.args[2] is None
    record.assert_not_called()


def test_device_record_failure_does_not_fail_the_save():
    db = MagicMock()
    with patch.object(ingest, "process_and_save_workout", AsyncMock(return_value="w-1")), \
         patch.object(ingest, "_set_device_name"), \
         patch.object(garmin_official, "record_device_model", side_effect=RuntimeError("db down")):
        assert asyncio.run(ingest.save_activity(db, "ath-1", dict(SUMMARY), {})) == "w-1"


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


