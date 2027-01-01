"""LLM_SCRUB_IDENTIFIERS through the real code path: what reaches the model/embedding HTTP
endpoint is scrubbed, while the caller's data (chat history, the safety guard's input) keeps the
original text."""
from __future__ import annotations

import contextlib
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import openai
import pytest
from google.genai import types

from app.config import settings
from app.services import ai_coach, identifier_scrub, llm_provider, memory, safety_guard

NAME = "Jordan Riverside"
MESSAGE = (
    "Hi, it's Jordan Riverside. Email jordan.r@example.com or call 617-555-0199. "
    "Ran from 42.36012, -71.05891 this morning, 5x400m @ 4:05/km, HRV 62 ms."
)
IDENTIFIERS = ("Jordan", "Riverside", "jordan.r@example.com", "617-555-0199", "42.36012", "-71.05891")

CALENDAR = {
    "current_local_date": "2026-12-31", "current_local_weekday": "Thursday",
    "tomorrow_date": "2027-01-01", "tomorrow_weekday": "Friday", "timezone_offset_min": 0,
    "upcoming_weekdays": {},
}


def _completion(content="<response>Nice work.</response>", tool_calls=None):
    msg = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return {
        "id": "cmpl-1", "object": "chat.completion", "created": 0, "model": "qwen",
        "choices": [{"index": 0, "message": msg, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


@pytest.fixture
def http_client(monkeypatch):
    """A real _OpenAICompatClient whose HTTP transport records each request body."""
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json=_completion())

    real_openai = openai.OpenAI
    monkeypatch.setattr(
        openai, "OpenAI",
        lambda **kw: real_openai(**kw, http_client=httpx.Client(transport=httpx.MockTransport(handler))),
    )
    client = llm_provider._OpenAICompatClient("http://qwen.invalid/v1", None)
    client.sent = sent
    return client


@pytest.fixture(autouse=True)
def _scrub_on(monkeypatch):
    monkeypatch.setattr(settings, "LLM_SCRUB_IDENTIFIERS", True)
    identifier_scrub._name_cache.clear()
    yield
    identifier_scrub._name_cache.clear()


def _all_text(body: dict) -> str:
    return json.dumps(body["messages"])


@contextlib.contextmanager
def _coach_patches(client, history):
    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(settings, "OPENAI_API_BASE_URL", "http://qwen.invalid/v1"))
        stack.enter_context(patch.object(settings, "CHAT_MODEL", "qwen-chat"))
        stack.enter_context(patch.object(ai_coach, "_load_conversation_history", return_value=history))
        stack.enter_context(patch.object(ai_coach, "_athlete_local_calendar", return_value=dict(CALENDAR)))
        stack.enter_context(patch.object(ai_coach.time, "sleep"))
        stack.enter_context(patch.object(ai_coach, "should_skip_rag_for_message", return_value=True))
        stack.enter_context(patch.object(ai_coach, "_summarize_training_load", return_value={}))
        stack.enter_context(patch.object(ai_coach, "_summarize_biometrics", return_value={}))
        stack.enter_context(patch.object(ai_coach, "_summarize_athlete_profile", return_value={"timezone_offset_min": 0}))
        stack.enter_context(patch.object(safety_guard, "athlete_age_band", return_value="18+"))
        stack.enter_context(patch("app.services.llm_provider.get_chat_openai_client", return_value=client))
        yield


def test_chat_turn_reaches_the_provider_scrubbed_but_history_and_safety_guard_see_the_original(http_client):
    history = [
        {"role": "user", "content": "Earlier: my address is 123 Main St, I'm Jordan."},
        {"role": "assistant", "content": "Thanks Jordan, noted."},
    ]
    stored = json.loads(json.dumps(history))
    detect = MagicMock(wraps=safety_guard.detect)
    with _coach_patches(http_client, history), patch.object(safety_guard, "detect", detect), \
            identifier_scrub.use_athlete_names([NAME]):
        text, _ = ai_coach.get_coach_response_agentic(
            "ath-1", MESSAGE, db=MagicMock(), conversation_id="c1", tools_enabled=False,
        )

    assert text == "Nice work."
    assert http_client.sent, "no request reached the provider"
    sent = _all_text(http_client.sent[-1])
    for ident in IDENTIFIERS + ("123 Main St",):
        assert ident not in sent, ident
    for placeholder in ("[athlete]", "[email]", "[phone]", "[location]", "[address]"):
        assert placeholder in sent, placeholder
    # Coaching data survives, and the coach is told the name is withheld.
    assert "5x400m @ 4:05/km" in sent and "HRV 62 ms" in sent
    assert "name and contact details are withheld" in sent
    # Our own checks and the stored history keep the original text.
    assert detect.call_args.args[0] == MESSAGE
    assert history == stored


def test_tool_results_are_scrubbed_but_tool_calls_are_not(http_client):
    contents = [
        types.Content(role="user", parts=[types.Part.from_text(text="How was Jordan's run?")]),
        types.Content(role="model", parts=[types.Part(function_call=types.FunctionCall(
            name="get_activity", args={"note": "Jordan Riverside", "id": "3f2a1c4e-1234-4abc-9def-123456789abc"}))]),
        types.Content(role="user", parts=[types.Part(function_response=types.FunctionResponse(
            name="get_activity",
            response={"title": "Jordan's tempo", "start_latlng": [42.36012, -71.05891], "avg_hr": 151,
                      "id": "3f2a1c4e-1234-4abc-9def-123456789abc"}))]),
    ]
    config = types.GenerateContentConfig(system_instruction="Coach for jordan.r@example.com")
    with identifier_scrub.use_athlete_names([NAME]):
        http_client.models.generate_content(model="qwen", contents=contents, config=config)

    messages = http_client.sent[-1]["messages"]
    assert messages[0] == {"role": "system", "content": "Coach for [email]"}
    assert messages[1]["content"] == "How was [athlete]'s run?"
    call = messages[2]["tool_calls"][0]["function"]
    assert call["name"] == "get_activity"
    assert json.loads(call["arguments"]) == {"note": "Jordan Riverside", "id": "3f2a1c4e-1234-4abc-9def-123456789abc"}
    assert json.loads(messages[3]["content"]) == {
        "title": "[athlete]'s tempo", "start_latlng": "[location]", "avg_hr": 151,
        "id": "3f2a1c4e-1234-4abc-9def-123456789abc",
    }
    # The caller's objects are untouched (they are the chat history).
    assert contents[0].parts[0].text == "How was Jordan's run?"
    assert contents[2].parts[0].function_response.response["title"] == "Jordan's tempo"
    assert config.system_instruction == "Coach for jordan.r@example.com"


def test_images_pass_through_untouched(http_client):
    img = types.Part.from_bytes(data=b"\x89PNG fake", mime_type="image/png")
    with identifier_scrub.use_athlete_names([NAME]):
        http_client.models.generate_content(
            model="qwen", contents=[types.Content(role="user", parts=[img, types.Part.from_text(text="Plan for Jordan")])],
        )
    blocks = http_client.sent[-1]["messages"][0]["content"]
    assert blocks[0]["type"] == "image_url" and blocks[0]["image_url"]["url"].startswith("data:image/png;base64,")
    assert blocks[1] == {"type": "text", "text": "Plan for [athlete]"}


def test_flag_off_sends_the_original(http_client, monkeypatch):
    monkeypatch.setattr(settings, "LLM_SCRUB_IDENTIFIERS", False)
    with identifier_scrub.use_athlete_names([NAME]):
        http_client.models.generate_content(model="qwen", contents=MESSAGE)
    assert http_client.sent[-1]["messages"][0]["content"] == MESSAGE
    assert "withheld" not in ai_coach.load_coach_instructions()


def test_streaming_call_is_scrubbed():
    seen: list[dict] = []

    class _Inner:
        def generate_content_stream(self, **kwargs):
            seen.append(kwargs)
            yield SimpleNamespace(candidates=[], text="<response>ok</response>", usage_metadata=None)

    client = SimpleNamespace(models=llm_provider._MeteredModels(_Inner(), "gemini"))
    with patch.object(ai_coach, "client_for_chat_model", return_value=client), \
            identifier_scrub.use_athlete_names([NAME]):
        import asyncio

        async def run():
            return [c async for c in ai_coach.get_coach_response_stream("ath-1", MESSAGE, db=None)]

        asyncio.run(run())

    assert len(seen) == 1
    prompt = seen[0]["contents"]
    for ident in IDENTIFIERS:
        assert ident not in prompt, ident
    assert "[athlete]" in prompt and "[email]" in prompt and "5x400m @ 4:05/km" in prompt


def test_embedding_inputs_are_scrubbed(monkeypatch):
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        data = [{"index": i, "embedding": [0.1] * settings.EMBEDDING_DIM} for i in range(len(body["input"]))]
        return httpx.Response(200, json={"data": data})

    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "openai")
    monkeypatch.setattr(settings, "EMBEDDING_API_BASE_URL", "http://embed.invalid/v1")
    monkeypatch.setattr(memory, "_embed_down_until", 0.0)
    monkeypatch.setattr(memory, "_get_http_client", lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    fact = "Jordan's cell is 617-555-0199; races the Riverside 10K? no: prefers 5x400m @ 4:05/km"
    with identifier_scrub.use_athlete_names([NAME]):
        vectors = memory.embed_texts([fact])
    assert len(vectors) == 1
    sent = bodies[0]["input"][0]
    assert "Jordan" not in sent and "617-555-0199" not in sent and "Riverside" not in sent
    assert "[athlete]" in sent and "[phone]" in sent and "5x400m @ 4:05/km" in sent
