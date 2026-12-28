"""The per-workout analysis context carries power and elevation from the workouts columns."""
from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

from app.routers import analysis

WORKOUT_ID = "11111111-1111-1111-1111-111111111111"


def _db_returning(row: dict) -> MagicMock:
    db = MagicMock()
    q = db.table.return_value
    for name in ("select", "eq", "maybe_single"):
        getattr(q, name).return_value = q
    q.execute.return_value = MagicMock(data=row)
    return db


def _workout_ctx(monkeypatch, row: dict) -> dict:
    captured: dict = {}

    def fake_get_or_compute(db, athlete_id, tier, analysis_type, scope_key, ctx, **kwargs):
        captured.update(analysis_type=analysis_type, scope_key=scope_key, ctx=ctx)
        return {"content": "ok"}

    monkeypatch.setattr(analysis, "_get_or_compute", fake_get_or_compute)
    monkeypatch.setattr(analysis, "_budget", lambda athlete_id: None)
    out = asyncio.run(
        analysis.workout_analysis(
            workout_id=WORKOUT_ID,
            athlete_id="ath-1",
            tier="premium",
            model_name="test-model",
            db=_db_returning(row),
        )
    )
    assert out["analysis"] == {"content": "ok"}
    assert captured["analysis_type"] == "workout"
    assert captured["scope_key"] == WORKOUT_ID
    return captured["ctx"]


BASE_ROW = {
    "id": WORKOUT_ID,
    "sport": "bike",
    "title": "Hill repeats",
    "started_at": "2026-12-20T08:00:00+00:00",
    "duration_seconds": 5400,
    "tss": 110,
    "avg_hr": 148,
    "max_hr": 176,
    "distance_m": 52000,
}


def test_workout_with_power_and_elevation_includes_them(monkeypatch):
    row = {**BASE_ROW, "avg_power_w": 215, "norm_power_w": 238, "elevation_gain_m": 842.5}
    ctx = _workout_ctx(monkeypatch, row)

    assert ctx["avg_power"] == 215
    assert ctx["normalized_power"] == 238
    assert ctx["elevation_gain_meters"] == 842.5

    prompt = analysis._prompt("workout", ctx)
    assert "'avg_power': 215" in prompt
    assert "'normalized_power': 238" in prompt
    assert "'elevation_gain_meters': 842.5" in prompt


def test_workout_without_power_or_elevation_omits_them(monkeypatch):
    row = {**BASE_ROW, "sport": "run", "avg_power_w": None, "norm_power_w": None, "elevation_gain_m": None}
    ctx = _workout_ctx(monkeypatch, row)

    for key in ("avg_power", "normalized_power", "max_power", "elevation_gain_meters"):
        assert key not in ctx
    assert ctx["duration_secs"] == 5400
    assert ctx["distance_meters"] == 52000

    prompt = analysis._prompt("workout", ctx)
    assert "'avg_power'" not in prompt
    assert "'normalized_power'" not in prompt
    assert "'elevation_gain_meters'" not in prompt
    assert "None" not in prompt.split("ContextJSON:", 1)[1]


def test_zero_elevation_is_kept(monkeypatch):
    ctx = _workout_ctx(monkeypatch, {**BASE_ROW, "elevation_gain_m": 0})
    assert ctx["elevation_gain_meters"] == 0


def test_power_workout_fallback_mentions_power():
    ctx = {"sport": "bike", "duration_secs": 3600, "avg_power": 215, "normalized_power": 238}
    assert "avg power 215 W" in analysis._fallback_content("workout", ctx)
