"""Local-only AI (compliance U1a): under the default config no code path builds a Gemini client
or sends anything to Google. All LLM work goes to the OpenAI-compatible endpoint; a failure
there is reported as "coach is busy", never passed on to Gemini."""
from __future__ import annotations

import asyncio
import base64
import contextlib
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from google.genai import types

from app.config import settings
from app.services import ai_coach, analysis_cache, coach_tools, llm_provider, memory, plan_import


@pytest.fixture
def local(monkeypatch):
    """The production shape: local endpoint + model ids, Gemini settings left at their defaults."""
    monkeypatch.setattr(settings, "OPENAI_API_BASE_URL", "http://qwen.invalid/v1")
    monkeypatch.setattr(settings, "LLM_MODEL", "qwen3.5-35b")
    monkeypatch.setattr(settings, "CHAT_MODEL", "qwen3.5-35b-chat")
    for fn in (llm_provider.get_llm_client, llm_provider.get_chat_openai_client):
        fn.cache_clear()
    yield settings
    for fn in (llm_provider.get_llm_client, llm_provider.get_chat_openai_client):
        fn.cache_clear()


@pytest.fixture
def no_genai(monkeypatch):
    """Any attempt to build a google-genai client fails the test."""
    from google import genai

    built = MagicMock(side_effect=AssertionError("a Gemini client was constructed"))
    monkeypatch.setattr(genai, "Client", built)
    return built


# --- provider selection -----------------------------------------------------------------------


def test_defaults_are_local_only():
    assert settings.LLM_PROVIDER == "openai"
    assert settings.ALLOW_GEMINI is False
    assert llm_provider.gemini_allowed() is False
    assert llm_provider.llm_provider_name() == "openai"
    assert llm_provider.gemini_fallback_model() == ""


@pytest.mark.parametrize(
    "allow,free,provider",
    [
        (False, True, "gemini"),   # LLM_PROVIDER=gemini alone isn't enough
        (False, False, "gemini"),  # nor with a paid key
        (True, True, "gemini"),    # nor opted in on the free tier
    ],
)
def test_gemini_needs_opt_in_and_a_paid_key(monkeypatch, allow, free, provider):
    monkeypatch.setattr(settings, "ALLOW_GEMINI", allow)
    monkeypatch.setattr(settings, "GEMINI_FREE_TIER", free)
    monkeypatch.setattr(settings, "LLM_PROVIDER", provider)
    assert llm_provider.llm_provider_name() == "openai"
    assert llm_provider.gemini_fallback_model() == ""


def test_gemini_only_with_full_opt_in(gemini_opt_in):
    assert llm_provider.llm_provider_name() == "gemini"


def test_no_gemini_client_is_constructed_under_default_config(local, no_genai, monkeypatch):
    monkeypatch.setattr(plan_import, "_client", None)
    assert isinstance(llm_provider.get_llm_client(), llm_provider._OpenAICompatClient)
    assert isinstance(llm_provider.get_chat_openai_client(), llm_provider._OpenAICompatClient)
    assert isinstance(llm_provider.get_plan_import_client(), llm_provider._OpenAICompatClient)
    assert isinstance(plan_import._import_client(), llm_provider._OpenAICompatClient)
    # Even LLM_PROVIDER=gemini without the opt-in stays local.
    monkeypatch.setattr(settings, "LLM_PROVIDER", "gemini")
    llm_provider.get_llm_client.cache_clear()
    assert isinstance(llm_provider.get_llm_client(), llm_provider._OpenAICompatClient)
    no_genai.assert_not_called()


def test_module_level_clients_are_not_gemini():
    """The clients the app built at import (tests run with default config) aren't genai clients."""
    for client in (ai_coach._client, analysis_cache._client, memory._llm_client):
        assert not type(client).__module__.startswith("google.genai")


def test_resolve_model_never_sends_a_gemini_id_when_a_local_model_is_set(local):
    assert llm_provider.resolve_model("gemini-3.5-flash-lite", settings.GEMINI_MODEL) == "qwen3.5-35b"
    assert llm_provider.chat_model() == "qwen3.5-35b-chat"
    assert ai_coach._chat_candidates("gemini-3.5-flash-lite") == ["qwen3.5-35b-chat"]


# --- startup guard ----------------------------------------------------------------------------


def test_production_refuses_to_start_with_free_tier_gemini(monkeypatch):
    from app.main import validate_production_config

    monkeypatch.setattr(settings, "APP_ENV", "production")
    monkeypatch.setattr(settings, "TEST_ATHLETE_ID", None)
    monkeypatch.setattr(settings, "ALLOW_GEMINI", True)
    monkeypatch.setattr(settings, "GEMINI_FREE_TIER", True)
    with pytest.raises(RuntimeError, match="GEMINI_FREE_TIER"):
        asyncio.run(validate_production_config())


def test_free_tier_gemini_outside_production_only_warns_and_stays_off(monkeypatch):
    monkeypatch.setattr(settings, "ALLOW_GEMINI", True)
    monkeypatch.setattr(settings, "GEMINI_FREE_TIER", True)
    assert llm_provider.ai_config_problems()
    assert llm_provider.llm_provider_name() == "openai"


def test_default_config_has_no_ai_problems():
    assert llm_provider.ai_config_problems() == []


# --- coach chat -------------------------------------------------------------------------------


CALENDAR = {
    "current_local_date": "2026-12-31",
    "current_local_weekday": "Thursday",
    "tomorrow_date": "2027-01-01",
    "tomorrow_weekday": "Friday",
    "timezone_offset_min": 0,
    "upcoming_weekdays": [],
}


@contextlib.contextmanager
def _coach_patches(local_client):
    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(ai_coach, "_load_conversation_history", return_value=[]))
        stack.enter_context(patch.object(ai_coach, "_athlete_local_calendar", return_value=dict(CALENDAR)))
        stack.enter_context(patch.object(ai_coach.time, "sleep"))
        stack.enter_context(patch.object(ai_coach, "should_skip_rag_for_message", return_value=True))
        stack.enter_context(patch.object(ai_coach, "_summarize_training_load", return_value={}))
        stack.enter_context(patch.object(ai_coach, "_summarize_biometrics", return_value={}))
        stack.enter_context(patch.object(ai_coach, "_summarize_athlete_profile", return_value={"timezone_offset_min": 0}))
        stack.enter_context(patch("app.services.llm_provider.get_chat_openai_client", return_value=local_client))
        yield


def _text_response(text):
    part = SimpleNamespace(text=text, thought=False, function_call=None, function_response=None)
    return SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[part]), grounding_metadata=None)], text=text)


def test_local_failure_says_busy_and_never_falls_back(local):
    qwen = MagicMock()
    qwen.models.generate_content.side_effect = RuntimeError("Error code: 503 - loading model")
    with _coach_patches(qwen), patch.object(ai_coach._client.models, "generate_content") as other:
        text, sources = ai_coach.get_coach_response_agentic("ath-1", "hi", db=MagicMock(), model_name="gemini-3.5-flash-lite")
    assert text == ai_coach.COACH_BUSY_REPLY and sources == []
    assert {c.kwargs["model"] for c in qwen.models.generate_content.call_args_list} == {"qwen3.5-35b-chat"}
    other.assert_not_called()
    assert ai_coach.COACH_BUSY_REPLY in ai_coach.COACH_FAILURE_REPLIES  # debriefs skip it


def test_chat_runs_on_the_local_model_and_ignores_per_user_gemini_ids(local):
    qwen = MagicMock()
    qwen.models.generate_content.return_value = _text_response("<response>from qwen</response>")
    with _coach_patches(qwen):
        text, _ = ai_coach.get_coach_response_agentic("ath-1", "hi", db=MagicMock(), model_name="gemini-3.5-flash-lite")
    assert text == "from qwen"
    config = qwen.models.generate_content.call_args.kwargs["config"]
    assert not any(getattr(t, "google_search", None) is not None for t in (config.tools or []))


def test_turn_deadline_keeps_no_gemini_reserve_when_local(local, monkeypatch):
    monkeypatch.setattr(settings, "CHAT_REQUEST_TIMEOUT_SEC", 120)
    now = ai_coach.time.perf_counter()
    # 50 s left: all of it goes to the local model (no 30 s reserve for a fallback).
    assert ai_coach._chat_model_timeout(now + 50.0) == pytest.approx(50.0, abs=1.0)


def test_title_memory_and_analysis_use_the_local_model(local):
    with patch.object(ai_coach._client.models, "generate_content", return_value=SimpleNamespace(text="Long Run Plan")) as gen, \
            patch.object(ai_coach, "_load_conversation_history", return_value=[{"role": "user", "content": "plan my long run"}]):
        ai_coach.generate_coach_conversation_title(MagicMock(), "ath-1", "c1", model_name="gemini-3.5-flash-lite")
    assert gen.call_args.kwargs["model"] == "qwen3.5-35b"

    with patch.object(analysis_cache._client.models, "generate_content", return_value=SimpleNamespace(text="Fine.")) as gen:
        _, used = analysis_cache.generate_gemini_analysis("prompt", "gemini-3.1-flash-lite")
    assert used == "qwen3.5-35b" and gen.call_args.kwargs["model"] == "qwen3.5-35b"


def test_memory_extraction_uses_the_local_model(local):
    excerpt = [
        {"role": "user", "content": "My marathon is on April 20th, I want to break 3 hours."},
        {"role": "assistant", "content": "Great goal, noted."},
    ]
    with patch.object(memory._llm_client.models, "generate_content", return_value=SimpleNamespace(text="[]")) as gen, \
            patch.object(memory, "list_coach_memories", return_value=[]), \
            patch.object(memory, "_athlete_local_today", return_value=date(2026, 12, 31)):
        memory.extract_and_save_memories("ath-1", excerpt, MagicMock(), model_name="gemini-3.1-flash-lite")
    assert gen.call_args.kwargs["model"] == "qwen3.5-35b"


# --- plan import ------------------------------------------------------------------------------


def test_plan_import_uses_one_local_model(local):
    assert plan_import.import_models() == ["qwen3.5-35b"]


def test_plan_import_retries_from_document_text_when_the_photo_request_fails(local, monkeypatch):
    calls = []

    def gen(*, model, contents, config):
        has_image = any(getattr(p, "inline_data", None) for c in contents for p in c.parts)
        calls.append(has_image)
        if has_image:
            raise RuntimeError("Error code: 400 - image input is not supported")
        return SimpleNamespace(parsed=None, text='```json\n{"sessions": [], "unclear": []}\n```')

    client = MagicMock()
    client.models.generate_content.side_effect = gen
    image = types.Part.from_bytes(data=b"\x89PNG....", mime_type="image/png")
    history = [{"role": "user", "content": "plan", "image_urls": ["u"], "attachments": [{"name": "plan.pdf", "content": "Mon: 60 min easy"}]}]
    monkeypatch.setattr(plan_import, "_reserve_athlete_import", lambda a, t: (True, False))
    monkeypatch.setattr(plan_import, "_release_athlete_import", lambda *a: None)
    with patch.object(plan_import, "_import_client", return_value=client):
        out = plan_import.run_import(
            {"start_date": "2027-01-04", "end_date": "2027-01-10"},
            athlete_id="ath-1", db=MagicMock(), history=history, current_message="import it",
            load_images=lambda urls: [image],
        )
    assert calls == [True, False]
    assert out["error"] == "nothing_to_import"  # read fine, just no sessions in this fake


# --- OpenAI-compatible request translation ----------------------------------------------------


def test_images_are_sent_as_image_url_parts_for_the_vision_model():
    image = types.Part.from_bytes(data=b"img-bytes", mime_type="image/jpeg")
    contents = [types.Content(role="user", parts=[image, types.Part.from_text(text="read this plan")])]
    msgs = llm_provider._gemini_contents_to_openai_messages(contents, "sys")
    user = msgs[1]
    assert user["role"] == "user"
    assert user["content"][0] == {
        "type": "image_url",
        "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(b"img-bytes").decode()},
    }
    assert user["content"][1] == {"type": "text", "text": "read this plan"}


def test_response_schema_becomes_a_json_schema_response_format():
    cfg = types.GenerateContentConfig(response_mime_type="application/json", response_schema=plan_import.RESPONSE_SCHEMA)
    rf = llm_provider._response_format(cfg)
    assert rf["type"] == "json_schema"
    assert rf["json_schema"]["schema"]["type"] == "object"
    assert llm_provider._response_format(types.GenerateContentConfig(response_mime_type="application/json")) == {"type": "json_object"}
    assert llm_provider._response_format(types.GenerateContentConfig(temperature=0.1)) is None


def test_shim_passes_response_format_through():
    raw = MagicMock()
    raw.chat.completions.create.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content='{"sessions": []}', tool_calls=None, reasoning_content=None))],
        usage=None,
    )
    models = llm_provider._OpenAICompatModels(raw)
    cfg = types.GenerateContentConfig(response_mime_type="application/json", response_schema=plan_import.RESPONSE_SCHEMA)
    models.generate_content(model="qwen", contents="x", config=cfg)
    assert raw.chat.completions.create.call_args.kwargs["response_format"]["type"] == "json_schema"


# --- data minimization ------------------------------------------------------------------------


@pytest.mark.parametrize("dob,band", [("2011-06-01", "13-17"), ("2008-12-31", "18+"), (None, None), ("bad", None)])
def test_age_band(dob, band):
    assert ai_coach.age_band(dob, today=date(2026, 12, 31)) == band


def test_schedule_workout_doesnt_read_the_display_name():
    db = MagicMock()
    db.table.return_value.select.return_value.eq.return_value.maybe_single.return_value.execute.return_value = SimpleNamespace(data={})
    coach_tools.handle_schedule_workout(
        {"date": "2027-01-04", "sport": "run", "focus_zone": "Endurance", "duration_minutes": 30}, athlete_id="a", db=db
    )
    for call in db.table.return_value.select.call_args_list:
        assert "display_name" not in str(call.args)


# --- end to end through the API ---------------------------------------------------------------


def test_coach_message_endpoint_says_busy_when_the_local_model_is_down(coach_client, local, monkeypatch):
    """POST /v1/coach/message runs the real coach loop; the local model fails, the athlete gets
    the busy message and nothing is sent anywhere else."""
    from app.routers import coach as coach_router

    qwen = MagicMock()
    qwen.models.generate_content.side_effect = RuntimeError("Connection refused")
    monkeypatch.setattr(coach_router, "generate_coach_conversation_title", lambda *a, **k: "Chat")
    with _coach_patches(qwen), patch.object(ai_coach._client.models, "generate_content") as other, \
            patch.object(ai_coach, "_build_system_context", return_value="ctx", create=True):
        response = coach_client.post("/v1/coach/message", json={"message": "how should I train today?", "recent_tss": 0})
    assert response.status_code == 200, response.text
    assert response.json()["reply"] == ai_coach.COACH_BUSY_REPLY
    assert qwen.models.generate_content.called
    other.assert_not_called()


# --- review follow-ups ------------------------------------------------------------------------


def test_scrub_keeps_common_words_that_match_lowercase_name_parts():
    terms = ["Will May", "Will", "May"]
    assert coach_tools.scrub_search_query("will tapering in may help my race", terms) == "will tapering in may help my race"
    assert coach_tools.scrub_search_query("Will May race results", terms) == "race results"
    assert coach_tools.scrub_search_query("May marathon", terms) == "marathon"


def test_local_turn_past_its_deadline_ends_busy_without_another_request(local, monkeypatch):
    qwen = MagicMock()
    monkeypatch.setattr(settings, "CHAT_TURN_DEADLINE_SEC", 0)
    with _coach_patches(qwen):
        text, _ = ai_coach.get_coach_response_agentic("ath-1", "hi", db=MagicMock())
    assert text == ai_coach.COACH_BUSY_REPLY
    qwen.models.generate_content.assert_not_called()


def test_plan_import_does_not_retry_text_only_when_the_endpoint_is_down():
    assert not plan_import._photo_request_rejected(["qwen: The read operation timed out"])
    assert not plan_import._photo_request_rejected(["qwen: 503 UNAVAILABLE"])
    assert not plan_import._photo_request_rejected([])
    assert plan_import._photo_request_rejected(["qwen: Error code: 400 - image input is not supported"])
    assert plan_import._photo_request_rejected(["qwen: unreadable response"])


def test_age_band_under_13_is_not_reported_as_a_teen():
    assert ai_coach.age_band("2015-06-01", today=date(2026, 12, 31)) == "under 13"
