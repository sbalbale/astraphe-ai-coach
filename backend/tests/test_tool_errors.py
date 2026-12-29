"""L7: failed tool calls don't hand raw exception text to the model or MCP clients."""
from __future__ import annotations

from unittest.mock import MagicMock

from fastapi import HTTPException

from app.services import coach_tools
from app.services.tool_errors import safe_error_message, tool_error

SECRET = 'relation "public.secret_table" does not exist (host db.internal:5432)'


def test_unexpected_exception_becomes_a_generic_code():
    res = tool_error(RuntimeError(SECRET))
    assert res["error"] == "tool_failed"
    assert "secret_table" not in str(res) and "db.internal" not in str(res)
    assert tool_error(KeyError(SECRET), "save_memory_failed")["error"] == "save_memory_failed"


def test_deliberate_errors_keep_their_message():
    assert tool_error(ValueError("date must be YYYY-MM-DD")) == {"error": "date must be YYYY-MM-DD"}
    assert safe_error_message(HTTPException(503, "Database temporarily unavailable, please retry.")) == (
        "Database temporarily unavailable, please retry."
    )
    assert safe_error_message(HTTPException(500, {"nested": "obj"})) is None


def test_library_value_errors_that_quote_input_are_hidden():
    import json

    import pydantic

    class M(pydantic.BaseModel):
        n: int

    try:
        M(n=SECRET)
    except pydantic.ValidationError as e:
        assert safe_error_message(e) is None
    try:
        json.loads("{" + SECRET)
    except json.JSONDecodeError as e:
        assert safe_error_message(e) is None
    assert safe_error_message(UnicodeDecodeError("utf-8", b"\xff", 0, 1, SECRET)) is None


def test_quota_and_premium_errors_keep_their_message():
    from app.services.gemini_quota import GeminiQuotaExceededError
    from app.services.premium_requests import PremiumRequestError

    assert "quota exceeded" in safe_error_message(GeminiQuotaExceededError("m", 12))
    assert safe_error_message(PremiumRequestError(403, "Premium required")) == "Premium required"


def _failing_db():
    db = MagicMock()
    db.table.side_effect = RuntimeError(SECRET)
    return db


def test_clear_training_plans_db_failure_is_not_echoed():
    res = coach_tools.handle_clear_training_plans(
        {"start_date": "2026-11-02", "end_date": "2026-11-03"}, athlete_id="a", db=_failing_db()
    )
    assert res == {"error": "training_plans_delete_failed"}


def test_clear_training_plans_validation_message_is_kept():
    res = coach_tools.handle_clear_training_plans({"start_date": "nope", "end_date": "2026-11-03"}, athlete_id="a", db=MagicMock())
    assert res["error"].startswith("invalid start_date:")


def test_coach_context_db_failures_are_not_echoed():
    from app.services import ai_coach

    out = ai_coach._load_conversation_history(_failing_db(), "a", "conv-1")
    assert out[0]["content"] == "history_load_failed"
    assert ai_coach._summarize_athlete_profile(_failing_db(), "a") == {"error": "athlete_profile_query_failed"}


def test_workout_data_db_failure_is_not_echoed():
    from app.services import coach_workout_data

    res = coach_workout_data.log_workout_sync(_failing_db(), "a", {"date": "2026-11-02", "sport": "run", "duration_minutes": 30})
    assert res == {"error": "log_workout_failed"}


def test_save_memory_failure_is_not_echoed(monkeypatch):
    from app.services import memory

    def boom(*a, **k):
        raise RuntimeError(SECRET)

    monkeypatch.setattr(memory, "save_coach_memory", boom)
    res = coach_tools.handle_save_memory({"content": "likes hills"}, athlete_id="a", db=MagicMock())
    assert res["error"] == "save_memory_failed" and "secret_table" not in str(res)
