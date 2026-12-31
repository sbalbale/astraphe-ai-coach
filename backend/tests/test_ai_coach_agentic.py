from __future__ import annotations

import contextlib
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from google.genai import types

from app.services import ai_coach
from app.services import coach_tools


def _text_part(text, thought=False):
    return SimpleNamespace(text=text, function_call=None, function_response=None, thought=thought)


def _fc_part(name, args=None):
    fc = types.FunctionCall(name=name, args=args or {})
    return SimpleNamespace(text=None, function_call=fc, function_response=None, thought=False)


def _response(parts):
    content = SimpleNamespace(parts=parts)
    cand = SimpleNamespace(content=content, grounding_metadata=None)
    return SimpleNamespace(candidates=[cand], text=None)


def _empty_response():
    return SimpleNamespace(candidates=[], text=None)


CALENDAR = {
    "current_local_date": "2026-05-20",
    "current_local_weekday": "Wednesday",
    "current_local_datetime": "2026-05-20T10:00:00",
    "tomorrow_date": "2026-05-21",
    "tomorrow_weekday": "Thursday",
    "upcoming_weekdays": {"Wednesday": "2026-05-20", "Thursday": "2026-05-21"},
}


@contextlib.contextmanager
def _db_patches():
    """
    Patches shared by every db-path test so only generate_content (and
    whatever else a given test cares about) varies. Explicitly stubs
    retrieve_relevant_memories/should_skip_rag_for_message (rather than
    letting a bare MagicMock db flow into them) since RAG would otherwise
    call the real embedding API (_client.models.embed_content), which is not
    mocked here and would attempt a real network call.
    """
    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(ai_coach, "_load_conversation_history", return_value=[]))
        stack.enter_context(patch.object(ai_coach, "_athlete_local_calendar", return_value=dict(CALENDAR)))
        stack.enter_context(patch.object(ai_coach.gemini_quota, "wait_for_slot"))
        stack.enter_context(patch.object(ai_coach.time, "sleep"))
        stack.enter_context(patch.object(ai_coach, "should_skip_rag_for_message", return_value=True))
        stack.enter_context(patch.object(ai_coach, "_summarize_training_load", return_value={}))
        stack.enter_context(patch.object(ai_coach, "_summarize_biometrics", return_value={}))
        stack.enter_context(
            patch.object(ai_coach, "_summarize_athlete_profile", return_value={"timezone_offset_min": 0})
        )
        yield


# ---------------------------------------------------------------------------
# No-db path
# ---------------------------------------------------------------------------


def test_agentic_no_db_returns_extracted_message():
    with patch.object(
        ai_coach._client.models,
        "generate_content",
        return_value=_response([_text_part("<response>All good!</response>")]),
    ), patch.object(ai_coach.gemini_quota, "wait_for_slot"):
        text, sources = ai_coach.get_coach_response_agentic("ath-1", "hi", db=None)
    assert text == "All good!"
    assert sources == []


def test_agentic_called_from_async_context_raises():
    async def _inner():
        ai_coach.get_coach_response_agentic("ath-1", "hi", db=MagicMock())

    import asyncio

    with pytest.raises(RuntimeError, match="async context"):
        asyncio.run(_inner())


# ---------------------------------------------------------------------------
# With db: plain text reply, no tools
# ---------------------------------------------------------------------------


def test_agentic_with_db_plain_text_reply():
    db = MagicMock()
    with _db_patches(), patch.object(
        ai_coach._client.models,
        "generate_content",
        return_value=_response([_text_part("<response>Nice work on that ride!</response>")]),
    ):
        text, sources = ai_coach.get_coach_response_agentic(
            "ath-1", "how'd my ride look", db=db, conversation_id=None
        )
    assert text == "Nice work on that ride!"
    assert sources == []


def test_agentic_no_candidates_falls_back():
    db = MagicMock()
    with _db_patches(), patch.object(
        ai_coach._client.models, "generate_content", return_value=_empty_response()
    ):
        text, sources = ai_coach.get_coach_response_agentic("ath-1", "hi", db=db)
    assert text == "Unable to complete coach response."


def test_agentic_no_content_parts_falls_back():
    db = MagicMock()
    empty_cand_response = SimpleNamespace(
        candidates=[SimpleNamespace(content=SimpleNamespace(parts=[]))], text=None
    )
    with _db_patches(), patch.object(
        ai_coach._client.models, "generate_content", return_value=empty_cand_response
    ):
        text, sources = ai_coach.get_coach_response_agentic("ath-1", "hi", db=db)
    assert text == "Unable to complete coach response."


# ---------------------------------------------------------------------------
# Tool calling loop
# ---------------------------------------------------------------------------


def test_agentic_single_tool_call_then_final_reply():
    db = MagicMock()
    responses = [
        _response([_fc_part("get_recent_workouts", {"limit": 5})]),
        _response([_text_part("<response>You had 3 rides this week.</response>")]),
    ]
    with _db_patches(), patch.object(
        ai_coach._client.models, "generate_content", side_effect=responses
    ), patch.dict(
        coach_tools.TOOL_HANDLERS, {"get_recent_workouts": lambda args, athlete_id, db: {"workouts": []}}
    ):
        text, sources = ai_coach.get_coach_response_agentic("ath-1", "how many rides this week", db=db)
    assert text == "You had 3 rides this week."


def test_agentic_preserves_thought_signature_on_function_call_parts():
    """Gemini 3+ 400s ("missing a thought_signature") if the follow-up request drops it."""
    db = MagicMock()
    sig_part = _fc_part("get_recent_workouts", {"limit": 5})
    sig_part.thought_signature = b"sig-123"
    responses = [_response([sig_part]), _response([_text_part("<response>ok</response>")])]
    seen_contents: list[list] = []

    def fake_generate(**kwargs):
        seen_contents.append(list(kwargs["contents"]))
        return responses[len(seen_contents) - 1]

    with _db_patches(), patch.object(
        ai_coach._client.models, "generate_content", side_effect=fake_generate
    ), patch.dict(
        coach_tools.TOOL_HANDLERS, {"get_recent_workouts": lambda args, athlete_id, db: {"workouts": []}}
    ):
        text, _ = ai_coach.get_coach_response_agentic("ath-1", "how many rides this week", db=db)
    assert text == "ok"
    model_turns = [c for c in seen_contents[1] if getattr(c, "role", None) == "model" and c.parts]
    assert model_turns[-1].parts[0].thought_signature == b"sig-123"


def test_agentic_unknown_tool_name_reports_error_to_model():
    db = MagicMock()
    responses = [
        _response([_fc_part("nonexistent_tool", {})]),
        _response([_text_part("<response>Handled it anyway.</response>")]),
    ]
    with _db_patches(), patch.object(ai_coach._client.models, "generate_content", side_effect=responses):
        text, _ = ai_coach.get_coach_response_agentic("ath-1", "do the thing", db=db)
    assert text == "Handled it anyway."


def test_agentic_tool_handler_exception_is_reported_as_error_result():
    db = MagicMock()

    def _raising_handler(args, athlete_id, db):
        raise RuntimeError("handler exploded")

    responses = [
        _response([_fc_part("get_recent_workouts", {})]),
        _response([_text_part("<response>Sorted despite the hiccup.</response>")]),
    ]
    with _db_patches(), patch.object(
        ai_coach._client.models, "generate_content", side_effect=responses
    ), patch.dict(coach_tools.TOOL_HANDLERS, {"get_recent_workouts": _raising_handler}):
        text, _ = ai_coach.get_coach_response_agentic("ath-1", "how'd it go", db=db)
    assert text == "Sorted despite the hiccup."


def test_agentic_schedule_workout_tracks_planned_date_for_language_correction():
    db = MagicMock()
    responses = [
        _response([_fc_part("schedule_workout", {"date": "2026-05-21"})]),
        _response([_text_part("<response>Scheduled for today, all set.</response>")]),
    ]

    def _schedule_handler(args, athlete_id, db):
        return {"planned_date": "2026-05-21", "status": "success"}

    with _db_patches(), patch.object(
        ai_coach._client.models, "generate_content", side_effect=responses
    ), patch.dict(coach_tools.TOOL_HANDLERS, {"schedule_workout": _schedule_handler}):
        text, _ = ai_coach.get_coach_response_agentic("ath-1", "schedule a ride tomorrow", db=db)
    # 2026-05-21 is tomorrow_date in CALENDAR -- "today" should be corrected to "tomorrow".
    assert "tomorrow" in text.lower()


def test_agentic_max_hops_exhausted_returns_fallback():
    db = MagicMock()
    # Every hop returns a tool call, never a final text response -> loop runs out.
    always_tool_call = _response([_fc_part("get_recent_workouts", {})])
    with _db_patches(), patch.object(
        ai_coach._client.models, "generate_content", return_value=always_tool_call
    ), patch.dict(
        coach_tools.TOOL_HANDLERS, {"get_recent_workouts": lambda a, b, c: {"workouts": []}}
    ), patch.object(ai_coach, "_agentic_max_tool_hops", return_value=2):
        text, _ = ai_coach.get_coach_response_agentic("ath-1", "hi", db=db)
    assert text == "Unable to complete coach response."


# ---------------------------------------------------------------------------
# Deterministic clear_training_plans backstop
# ---------------------------------------------------------------------------


def test_agentic_never_deletes_plans_on_keywords_alone():
    """No keyword backstop: a message is never turned into a deletion without the model
    choosing the tool, including one that says *not* to remove anything."""
    for msg in ("please clear my plan this week", "don't remove anything from my plan next week",
                "delete my calendar next week"):
        db = MagicMock()
        with _db_patches(), patch.object(
            ai_coach._client.models,
            "generate_content",
            return_value=_response([_text_part("<response>Okay.</response>")]),
        ), patch.object(ai_coach.coach_tools, "handle_clear_training_plans") as mock_clear:
            ai_coach.get_coach_response_agentic("ath-1", msg, db=db)
        mock_clear.assert_not_called()


def test_agentic_clear_without_week_qualifier_skips_backstop():
    db = MagicMock()
    with _db_patches(), patch.object(
        ai_coach._client.models,
        "generate_content",
        return_value=_response([_text_part("<response>Sure, which workout?</response>")]),
    ), patch.object(ai_coach.coach_tools, "handle_clear_training_plans") as mock_clear:
        ai_coach.get_coach_response_agentic("ath-1", "remove my workout", db=db)
    mock_clear.assert_not_called()


# ---------------------------------------------------------------------------
# Hop-error handling
# ---------------------------------------------------------------------------


def test_agentic_hop_error_after_mutating_tool_reports_honest_partial_success():
    db = MagicMock()
    responses = [
        _response([_fc_part("log_workout", {})]),
        RuntimeError("permanent failure, no retry signature"),
    ]
    with _db_patches(), patch.object(
        ai_coach._client.models, "generate_content", side_effect=responses
    ), patch.dict(coach_tools.TOOL_HANDLERS, {"log_workout": lambda a, b, c: {"status": "success"}}):
        text, _ = ai_coach.get_coach_response_agentic("ath-1", "log my workout", db=db)
    assert "made that change" in text


def test_agentic_hop_error_after_readonly_tool_reports_generic_error():
    db = MagicMock()
    responses = [
        _response([_fc_part("get_recent_workouts", {})]),
        RuntimeError("permanent failure"),
    ]
    with _db_patches(), patch.object(
        ai_coach._client.models, "generate_content", side_effect=responses
    ), patch.dict(
        coach_tools.TOOL_HANDLERS, {"get_recent_workouts": lambda a, b, c: {"workouts": []}}
    ):
        text, _ = ai_coach.get_coach_response_agentic("ath-1", "how'd I do", db=db)
    assert "ran into an error" in text


def test_agentic_hop_error_with_no_prior_tool_reraises(gemini_opt_in):
    db = MagicMock()
    with _db_patches(), patch.object(
        ai_coach._client.models, "generate_content", side_effect=RuntimeError("total failure")
    ):
        with pytest.raises(RuntimeError, match="total failure"):
            ai_coach.get_coach_response_agentic("ath-1", "hi", db=db)


def test_agentic_transient_error_retries_then_succeeds():
    db = MagicMock()
    call_count = {"n": 0}

    def _side_effect(*, model, contents, config):
        call_count["n"] += 1
        if call_count["n"] < 2:
            raise RuntimeError("503 UNAVAILABLE")
        return _response([_text_part("<response>Recovered after retry.</response>")])

    with _db_patches(), patch.object(ai_coach._client.models, "generate_content", side_effect=_side_effect):
        text, _ = ai_coach.get_coach_response_agentic("ath-1", "hi", db=db)
    assert call_count["n"] == 2
    assert text == "Recovered after retry."


def test_agentic_falls_back_to_second_model_on_overload(gemini_opt_in):
    db = MagicMock()
    seen_models = []

    def _side_effect(*, model, contents, config):
        seen_models.append(model)
        if model == "primary-model":
            raise RuntimeError("quota exceeded for primary")
        return _response([_text_part("<response>Fallback model handled it.</response>")])

    with _db_patches(), patch.object(
        ai_coach._client.models, "generate_content", side_effect=_side_effect
    ), patch.object(ai_coach.settings, "GEMINI_FALLBACK_MODEL", "fallback-model"):
        text, _ = ai_coach.get_coach_response_agentic(
            "ath-1", "hi", db=db, model_name="primary-model"
        )
    assert seen_models[0] == "primary-model"
    assert "fallback-model" in seen_models
    assert text == "Fallback model handled it."


# ---------------------------------------------------------------------------
# Progress callback plumbing
# ---------------------------------------------------------------------------


def test_agentic_progress_callback_receives_context_and_thinking_and_tool_events():
    db = MagicMock()
    events = []
    responses = [
        _response([_fc_part("get_recent_workouts", {})]),
        _response([_text_part("<response>Done.</response>")]),
    ]
    with _db_patches(), patch.object(
        ai_coach._client.models, "generate_content", side_effect=responses
    ), patch.dict(
        coach_tools.TOOL_HANDLERS, {"get_recent_workouts": lambda a, b, c: {"workouts": []}}
    ):
        ai_coach.get_coach_response_agentic("ath-1", "hi", db=db, progress_callback=events.append)
    statuses = [e["status"] for e in events]
    assert "context_ready" in statuses
    assert "thinking" in statuses
    assert "tool" in statuses


def test_agentic_tools_disabled_is_one_model_call_with_no_tools():
    db = MagicMock()
    seen: list[dict] = []

    def fake_generate(**kwargs):
        seen.append(kwargs)
        return _response([_text_part("<response>ok</response>")])

    with _db_patches(), patch.object(ai_coach._client.models, "generate_content", side_effect=fake_generate):
        text, _ = ai_coach.get_coach_response_agentic("ath-1", "write a note", db=db, tools_enabled=False)
    assert text == "ok"
    assert len(seen) == 1
    assert not seen[0]["config"].tools
    assert seen[0]["config"].system_instruction


def test_agentic_fails_over_to_the_fallback_model_after_one_transient_error(gemini_opt_in):
    """A failing call can itself take 10+ s, so the primary is not retried when a fallback exists."""
    db = MagicMock()
    calls: list[str] = []

    def _side_effect(*, model, contents, config):
        calls.append(model)
        if model == "primary-model":
            raise RuntimeError("Server disconnected without sending a response")
        return _response([_text_part("<response>fallback ok</response>")])

    with _db_patches(), patch.object(
        ai_coach._client.models, "generate_content", side_effect=_side_effect
    ), patch.object(ai_coach.settings, "GEMINI_FALLBACK_MODEL", "fallback-model"), patch.object(
        ai_coach.time, "sleep"
    ) as mock_sleep:
        text, _sources = ai_coach.get_coach_response_agentic("ath-1", "hi", db=db, model_name="primary-model")
    assert text == "fallback ok"
    assert calls == ["primary-model", "fallback-model"]  # one primary attempt, no retries
    mock_sleep.assert_not_called()


def test_agentic_fails_over_when_the_primary_request_times_out(gemini_opt_in):
    """Production: gemini-3.5-flash-lite hung for the 45 s request timeout and httpx raised
    ReadTimeout("The read operation timed out"), which was not matched as transient."""
    import httpx

    db = MagicMock()
    calls: list[str] = []

    def _side_effect(*, model, contents, config):
        calls.append(model)
        if model == "primary-model":
            raise httpx.ReadTimeout("The read operation timed out")
        return _response([_text_part("<response>fallback ok</response>")])

    with _db_patches(), patch.object(
        ai_coach._client.models, "generate_content", side_effect=_side_effect
    ), patch.object(ai_coach.settings, "GEMINI_FALLBACK_MODEL", "fallback-model"):
        text, _sources = ai_coach.get_coach_response_agentic("ath-1", "hi", db=db, model_name="primary-model")
    assert text == "fallback ok"
    assert calls == ["primary-model", "fallback-model"]


def test_should_fallback_chat_model_on_timeouts():
    assert ai_coach._should_fallback_chat_model("The read operation timed out")
    assert ai_coach._should_fallback_chat_model("504 Gateway Timeout")
    assert not ai_coach._should_fallback_chat_model("400 INVALID_ARGUMENT")


def test_agentic_still_retries_when_there_is_no_fallback_model():
    db = MagicMock()
    calls = {"n": 0}

    def _side_effect(*, model, contents, config):
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("503 UNAVAILABLE")
        return _response([_text_part("<response>ok</response>")])

    with _db_patches(), patch.object(
        ai_coach._client.models, "generate_content", side_effect=_side_effect
    ), patch.object(ai_coach.settings, "GEMINI_FALLBACK_MODEL", "same-model"):
        text, _ = ai_coach.get_coach_response_agentic("ath-1", "hi", db=db, model_name="same-model")
    assert text == "ok" and calls["n"] == 3


def test_agentic_drops_scratchpad_and_says_so_on_native_thinking_models():
    db = MagicMock()
    seen = {}

    def _side_effect(*, model, contents, config):
        seen["config"] = config
        return _response([_text_part("<response>ok</response>")])

    with _db_patches(), patch.object(
        ai_coach._client.models, "generate_content", side_effect=_side_effect
    ), patch.object(ai_coach.settings, "GEMINI_FALLBACK_MODEL", "gemini-3.1-flash-lite"):
        ai_coach.get_coach_response_agentic("ath-1", "hi", db=db, model_name="gemini-3.5-flash-lite")
    names = {d.name for t in seen["config"].tools for d in (getattr(t, "function_declarations", None) or [])}
    assert "internal_scratchpad" not in names and "get_workout_summary" in names
    assert seen["config"].system_instruction.endswith(ai_coach.SCRATCHPAD_UNAVAILABLE_NOTE)


def test_agentic_keeps_scratchpad_on_gemma():
    db = MagicMock()
    seen = {}

    def _side_effect(*, model, contents, config):
        seen["config"] = config
        return _response([_text_part("<response>ok</response>")])

    with _db_patches(), patch.object(
        ai_coach._client.models, "generate_content", side_effect=_side_effect
    ), patch.object(ai_coach.settings, "GEMINI_FALLBACK_MODEL", "gemma-4-26b-a4b-it"):
        ai_coach.get_coach_response_agentic("ath-1", "hi", db=db, model_name="gemma-4-31b-it")
    names = {d.name for t in seen["config"].tools for d in (getattr(t, "function_declarations", None) or [])}
    assert "internal_scratchpad" in names
    assert ai_coach.SCRATCHPAD_UNAVAILABLE_NOTE not in seen["config"].system_instruction


# --- Opt-in Gemini (ALLOW_GEMINI, paid key) + CHAT_LLM_PROVIDER=openai: chat on a self-hosted
# model, Gemini fallback. The default (local-only) has no fallback: test_local_only_ai.py. ----------


def _strata_settings():
    from contextlib import ExitStack

    stack = ExitStack()
    for name, value in {
        "ALLOW_GEMINI": True,
        "GEMINI_FREE_TIER": False,
        "LLM_PROVIDER": "gemini",
        "CHAT_LLM_PROVIDER": "openai",
        "CHAT_MODEL": "strata-model",
        "OPENAI_API_BASE_URL": "https://llm.example/v1",
        "GEMINI_FALLBACK_MODEL": "gemini-3.1-flash-lite",
    }.items():
        stack.enter_context(patch.object(ai_coach.settings, name, value))
    return stack


def test_chat_runs_on_the_self_hosted_model_and_gemini_stays_unused():
    db = MagicMock()
    strata = MagicMock()
    strata.models.generate_content.return_value = _response([_text_part("<response>from strata</response>")])
    with _strata_settings(), _db_patches(), patch(
        "app.services.llm_provider.get_chat_openai_client", return_value=strata
    ), patch.object(ai_coach._client.models, "generate_content") as gemini:
        # The athlete's configured Gemini model is ignored for the chat.
        text, _ = ai_coach.get_coach_response_agentic("ath-1", "hi", db=db, model_name="gemini-3.5-flash-lite")
    assert text == "from strata"
    assert strata.models.generate_content.call_args.kwargs["model"] == "strata-model"
    gemini.assert_not_called()


def test_any_self_hosted_failure_falls_back_to_gemini():
    """Not just transient errors: e.g. a 400 the local server returns for a request it can't take."""
    db = MagicMock()
    strata = MagicMock()
    strata.models.generate_content.side_effect = RuntimeError("Error code: 400 - bad request")
    with _strata_settings(), _db_patches(), patch(
        "app.services.llm_provider.get_chat_openai_client", return_value=strata
    ), patch.object(
        ai_coach._client.models, "generate_content", return_value=_response([_text_part("<response>from gemini</response>")])
    ) as gemini:
        text, _ = ai_coach.get_coach_response_agentic("ath-1", "hi", db=db)
    assert text == "from gemini"
    assert strata.models.generate_content.call_count == 1  # tried once, not retried
    assert gemini.call_args.kwargs["model"] == "gemini-3.1-flash-lite"


def test_self_hosted_chat_model_counts_as_native_thinking_and_skips_quota():
    from app.services import coach_tools, gemini_quota

    with _strata_settings():
        assert coach_tools.has_native_thinking("strata-model")
        assert coach_tools.scratchpad_dropped(["strata-model", "gemini-3.1-flash-lite"])
        with patch.object(gemini_quota, "_rpm_limit") as rpm:
            gemini_quota.wait_for_slot("strata-model")
        rpm.assert_not_called()
    assert not coach_tools.has_native_thinking("strata-model")  # off again without the setting


def test_after_a_self_hosted_failure_the_rest_of_the_turn_stays_on_gemini():
    """Each tool hop would otherwise wait on the failing self-hosted model again."""
    db = MagicMock()
    strata = MagicMock()
    strata.models.generate_content.side_effect = TimeoutError("timed out")
    gemini_calls: list[str] = []

    def _gemini(*, model, contents, config):
        gemini_calls.append(model)
        if len(gemini_calls) == 1:  # first hop: a tool call, so there is a second hop
            return _response([_fc_part("get_recent_workouts", {"limit": 5})])
        return _response([_text_part("<response>done</response>")])

    with _strata_settings(), _db_patches(), patch(
        "app.services.llm_provider.get_chat_openai_client", return_value=strata
    ), patch.object(ai_coach._client.models, "generate_content", side_effect=_gemini), patch.dict(
        coach_tools.TOOL_HANDLERS, {"get_recent_workouts": lambda args, athlete_id, db: {"workouts": []}}
    ):
        text, _ = ai_coach.get_coach_response_agentic("ath-1", "how many rides this week", db=db)
    assert text == "done"
    assert strata.models.generate_content.call_count == 1  # not asked again on hop 2
    assert gemini_calls == ["gemini-3.1-flash-lite", "gemini-3.1-flash-lite"]


# --- Gemini taking over a turn the self-hosted model started (thought signatures) -----------------


def _gemini_rejecting_unsigned_calls(reply_text, seen):
    """Fake Gemini 3: a 400 for any function_call part without a thought_signature, as the real
    API does."""

    def _gemini(*, model, contents, config):
        seen.append(contents)
        for c in contents:
            for p in getattr(c, "parts", None) or []:
                if getattr(p, "function_call", None) is not None and not getattr(p, "thought_signature", None):
                    raise RuntimeError("400 INVALID_ARGUMENT. Function call is missing a thought_signature")
        return _response([_text_part(f"<response>{reply_text}</response>")])

    return _gemini


def test_gemini_can_take_over_after_the_self_hosted_model_made_tool_calls(caplog):
    """Strata calls a tool on hop 0 and times out on hop 1: Gemini must finish the turn. It used
    to answer 400 (missing thought_signature) and the athlete got the error reply."""
    db = MagicMock()
    strata = MagicMock()
    strata.models.generate_content.side_effect = [
        _response([_fc_part("get_recent_workouts", {"note": "private-note-text"})]),
        TimeoutError("Request timed out."),
    ]
    seen: list = []
    with _strata_settings(), _db_patches(), patch(
        "app.services.llm_provider.get_chat_openai_client", return_value=strata
    ), patch.object(
        ai_coach._client.models, "generate_content", side_effect=_gemini_rejecting_unsigned_calls("from gemini", seen)
    ), patch.dict(
        coach_tools.TOOL_HANDLERS, {"get_recent_workouts": lambda args, athlete_id, db: {"workouts": ["private-result"]}}
    ), caplog.at_level("INFO", logger="app.services.ai_coach"):
        text, _ = ai_coach.get_coach_response_agentic("ath-1", "how many rides this week", db=db)

    assert text == "from gemini"
    fc_parts = [p for c in seen[0] for p in (c.parts or []) if getattr(p, "function_call", None)]
    assert [p.thought_signature for p in fc_parts] == [ai_coach._PLACEHOLDER_THOUGHT_SIGNATURE]
    logs = caplog.text
    # Per-call and per-turn lines; tool arguments and results stay out of the logs.
    assert "model_call hop=1 model=strata-model ok=False" in logs
    assert "model_call hop=1 model=gemini-3.1-flash-lite ok=True" in logs
    assert "turn ms=" in logs and "fallback=TimeoutError" in logs and "outcome=ok" in logs
    assert "tool hop=0 name=get_recent_workouts" in logs
    assert "private-note-text" not in logs and "private-result" not in logs


def test_contents_for_gemini_keeps_real_signatures_and_leaves_the_turn_unchanged():
    unsigned = types.Part(function_call=types.FunctionCall(name="a", args={}))
    signed = types.Part(function_call=types.FunctionCall(name="b", args={}), thought_signature=b"real-sig")
    text = types.Part.from_text(text="hi")
    contents = [
        types.Content(role="user", parts=[text]),
        types.Content(role="model", parts=[unsigned, signed]),
    ]
    out = ai_coach._contents_for_gemini(contents)
    assert out[0] is contents[0]  # nothing to change
    assert [p.thought_signature for p in out[1].parts] == [ai_coach._PLACEHOLDER_THOUGHT_SIGNATURE, b"real-sig"]
    assert contents[1].parts[0].thought_signature is None  # the turn's own contents are untouched
    assert ai_coach._contents_for_gemini("plain prompt") == "plain prompt"


def test_self_hosted_request_timeout_is_capped_by_the_turn_time_limit():
    db = MagicMock()
    strata = MagicMock()
    strata.models.generate_content.return_value = _response([_text_part("<response>ok</response>")])
    with _strata_settings(), patch.object(ai_coach.settings, "CHAT_TURN_DEADLINE_SEC", 100), _db_patches(), patch(
        "app.services.llm_provider.get_chat_openai_client", return_value=strata
    ):
        ai_coach.get_coach_response_agentic("ath-1", "hi", db=db)
    timeout = strata.models.generate_content.call_args.kwargs["timeout"]
    # 100 s turn minus the 30 s Gemini reserve (minus the few ms already used), not the 120 s cap.
    assert 60 < timeout <= 70


def test_self_hosted_request_keeps_its_120s_cap_with_time_to_spare():
    db = MagicMock()
    strata = MagicMock()
    strata.models.generate_content.return_value = _response([_text_part("<response>ok</response>")])
    with _strata_settings(), patch.object(ai_coach.settings, "CHAT_TURN_DEADLINE_SEC", 600), _db_patches(), patch(
        "app.services.llm_provider.get_chat_openai_client", return_value=strata
    ):
        ai_coach.get_coach_response_agentic("ath-1", "hi", db=db)
    assert strata.models.generate_content.call_args.kwargs["timeout"] == 120


def test_past_the_turn_time_limit_the_turn_goes_straight_to_gemini(caplog):
    db = MagicMock()
    strata = MagicMock()
    with _strata_settings(), patch.object(ai_coach.settings, "CHAT_TURN_DEADLINE_SEC", 40), _db_patches(), patch(
        "app.services.llm_provider.get_chat_openai_client", return_value=strata
    ), patch.object(
        ai_coach._client.models, "generate_content", return_value=_response([_text_part("<response>from gemini</response>")])
    ), caplog.at_level("INFO", logger="app.services.ai_coach"):
        text, _ = ai_coach.get_coach_response_agentic("ath-1", "hi", db=db)
    assert text == "from gemini"
    strata.models.generate_content.assert_not_called()  # 40 s - 30 s reserve leaves < 15 s
    assert "fallback=turn_time_limit" in caplog.text


def test_wrap_up_on_gemini_accepts_self_hosted_tool_calls():
    seen: list = []
    contents = [
        types.Content(role="user", parts=[types.Part.from_text(text="import my plan")]),
        types.Content(role="model", parts=[types.Part(function_call=types.FunctionCall(name="import_plan", args={}))]),
        types.Content(role="user", parts=[types.Part.from_function_response(name="import_plan", response={"ok": True})]),
    ]
    with _strata_settings(), patch.object(ai_coach.gemini_quota, "wait_for_slot"), patch.object(
        ai_coach._client.models, "generate_content", side_effect=_gemini_rejecting_unsigned_calls("summary", seen)
    ):
        text = ai_coach._wrap_up_after_tool_budget(contents, "sys", ["gemini-3.1-flash-lite"])
    assert text == "summary"
