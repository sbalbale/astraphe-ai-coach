"""postgrest's maybe_single().execute() returns None (not a response with data=None) when no
row matches. The conftest fake does the same; these pin the missing-row behaviour of a few
high-traffic paths so a bare ``res.data`` can't come back as an AttributeError / 500."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

from app.routers import activity_detail
from app.routers import athlete as athlete_router
from app.services import ai_coach, coach_notifications, coach_workout_data, notification_prefs
from app.services.time_utils import fetch_athlete_timezone_offset_min

ATHLETE_ID = "00000000-0000-4000-8000-000000000001"
WORKOUT_ID = "00000000-0000-4000-8000-0000000000aa"


def test_fake_maybe_single_matches_postgrest(fake_db):
    assert fake_db.table("athletes").select("*").eq("id", ATHLETE_ID).maybe_single().execute() is None


def test_profile_missing_athlete_is_404(coach_client):
    with patch.object(athlete_router, "_cache_get", AsyncMock(return_value=None)):
        res = coach_client.get("/v1/athlete/profile")
    assert res.status_code == 404


def test_zones_missing_athlete_falls_back_to_defaults(coach_client):
    with patch.object(athlete_router, "_cache_get", AsyncMock(return_value=None)), patch.object(
        athlete_router, "_cache_set", AsyncMock()
    ):
        res = coach_client.get("/v1/athlete/zones")
    assert res.status_code == 200
    assert len(res.json()["zones"]) > 0


def test_delete_missing_workout_is_404(coach_client):
    res = coach_client.delete(f"/v1/workouts/{WORKOUT_ID}")
    assert res.status_code == 404


def test_activity_detail_zone_defs_missing_athlete(fake_db):
    athlete, zones = asyncio.run(activity_detail._fetch_athlete_zone_defs(fake_db, ATHLETE_ID))
    assert athlete == {}
    assert zones


def test_service_helpers_missing_athlete_use_defaults(fake_db):
    assert fetch_athlete_timezone_offset_min(fake_db, ATHLETE_ID) == 0
    assert coach_notifications.load_prefs(fake_db, ATHLETE_ID) == notification_prefs.effective(None)
    assert "error" not in ai_coach._summarize_athlete_profile(fake_db, ATHLETE_ID)
    assert "error" not in coach_workout_data.get_athlete_zones_payload(fake_db, ATHLETE_ID)
