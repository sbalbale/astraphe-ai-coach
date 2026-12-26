"""One coach turn loads its context once: history, prompt file, profile/biometrics/load."""
from __future__ import annotations

import builtins
import contextlib
import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from google.genai import types

from app.services import ai_coach
from app.services import coach_tools


def _text_part(text):
    return SimpleNamespace(text=text, function_call=None, function_response=None, thought=False)


def _fc_part(name, args=None):
    fc = types.FunctionCall(name=name, args=args or {})
    return SimpleNamespace(text=None, function_call=fc, function_response=None, thought=False)


def _response(parts):
    return SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=parts), grounding_metadata=None)], text=None)


HISTORY = [
    {"role": "user" if i % 2 == 0 else "ai", "content": f"history-message-{i:02d}", "image_urls": [], "attachments": [], "created_at": f"t{i}"}
    for i in range(24)
]


@contextlib.contextmanager
def _turn_patches(history_mock, bio=None, profile=None, load=None):
    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(ai_coach, "_load_conversation_history", history_mock))
        stack.enter_context(patch.object(ai_coach.gemini_quota, "wait_for_slot"))
        stack.enter_context(patch.object(ai_coach.time, "sleep"))
        stack.enter_context(patch.object(ai_coach, "should_skip_rag_for_message", return_value=True))
        stack.enter_context(patch.object(ai_coach, "_calendar_before_note", return_value=None))
        stack.enter_context(patch.object(ai_coach, "_data_version", return_value=None))
        stack.enter_context(patch.object(ai_coach.session_reference, "referenced_sessions_note", return_value=None))
        stack.enter_context(patch.object(ai_coach, "_summarize_training_load", load or MagicMock(return_value={})))
        stack.enter_context(patch.object(ai_coach, "_summarize_biometrics", bio or MagicMock(return_value={})))
        stack.enter_context(
            patch.object(
                ai_coach, "_summarize_athlete_profile", profile or MagicMock(return_value={"timezone_offset_min": 0})
            )
        )
        yield


def _system_text(call) -> str:
    cfg = call.kwargs["config"]
    si = cfg.system_instruction
    return si if isinstance(si, str) else str(si)


def test_history_loaded_once_and_not_duplicated_in_system_context():
    history = MagicMock(return_value=list(HISTORY))
    responses = [
        _response([_fc_part("get_recent_workouts", {"limit": 5})]),
        _response([_fc_part("get_recent_workouts", {"limit": 3})]),
        _response([_text_part("<response>Done.</response>")]),
    ]
    with _turn_patches(history), patch.object(
        ai_coach._client.models, "generate_content", side_effect=responses
    ) as gen, patch.dict(
        coach_tools.TOOL_HANDLERS, {"get_recent_workouts": lambda args, athlete_id, db: {"workouts": []}}
    ):
        text, _ = ai_coach.get_coach_response_agentic("ath-1", "how was my week", db=MagicMock(), conversation_id="conv-1")
    assert text == "Done."
    assert history.call_count == 1
    assert gen.call_count == 3
    for call in gen.call_args_list:
        system = _system_text(call)
        assert "recent_messages" not in system
        assert "history-message-" not in system
        assert '"conversation": {"id": "conv-1"' in system
        assert '"created_at": "t23"' in system  # send times kept, text dropped
        # The history still reaches the model, once, as contents.
        contents_text = str(call.kwargs["contents"])
        assert contents_text.count("history-message-00") == 1
        assert contents_text.count("history-message-23") == 1


def test_context_json_names_conversation_without_messages():
    history = MagicMock(return_value=list(HISTORY))
    with _turn_patches(history):
        block, hist, offset = ai_coach.asyncio.run(
            ai_coach._assemble_agentic_context_parts_async(MagicMock(), "ath-1", "hi", conversation_id="conv-1")
        )
    assert hist == HISTORY
    assert offset == 0
    assert "recent_messages" not in block
    assert "history-message-" not in block
    assert '"conversation": {"id": "conv-1"' in block
    assert block.count('"created_at"') == 24


def test_context_json_keeps_history_load_failure():
    history = MagicMock(return_value=[{"role": "system", "content": "history_load_failed: boom", "image_urls": []}])
    with _turn_patches(history):
        block, _, _ = ai_coach.asyncio.run(
            ai_coach._assemble_agentic_context_parts_async(MagicMock(), "ath-1", "hi", conversation_id="conv-1")
        )
    assert "history_load_failed: boom" in block


def test_data_writing_tool_retires_context_cache():
    bio = MagicMock(return_value={})
    responses = [
        _response([_fc_part("log_biometrics", {"date": "2026-12-01", "hrv": 60})]),
        _response([_text_part("<response>Logged.</response>")]),
        _response([_text_part("<response>ok</response>")]),
    ]
    with _turn_patches(MagicMock(return_value=[]), bio=bio), patch.object(
        ai_coach._client.models, "generate_content", side_effect=responses
    ), patch.dict(
        coach_tools.TOOL_HANDLERS, {"log_biometrics": lambda args, athlete_id, db: {"ok": True}}
    ):
        ai_coach.get_coach_response_agentic("ath-1", "log hrv 60", db=MagicMock())
        ai_coach.get_coach_response_agentic("ath-1", "thanks", db=MagicMock())
    assert bio.call_count == 2


def test_invalidation_during_fetch_is_not_overwritten():
    def bio(db, athlete_id, *a):
        ai_coach.invalidate_context_cache(athlete_id)  # a sync lands mid-fetch
        return {"stale": True}

    with _turn_patches(MagicMock(return_value=[]), bio=MagicMock(side_effect=bio)):
        ai_coach.asyncio.run(ai_coach._get_context_parts_cached_async(MagicMock(), "ath-1"))
    assert "ath-1" not in ai_coach._context_parts_cache


def test_agentic_context_uses_parts_cache_across_turns():
    bio = MagicMock(return_value={"b": 1})
    profile = MagicMock(return_value={"timezone_offset_min": 60})
    load = MagicMock(return_value={"latest_pmc": None, "most_recent_workout_tss": 0.0})
    with _turn_patches(MagicMock(return_value=[]), bio=bio, profile=profile, load=load):
        for tss in (10.0, 42.0):
            block = ai_coach.asyncio.run(
                ai_coach._assemble_agentic_context_async(MagicMock(), "ath-1", "hi", current_tss=tss)
            )
            assert f'"most_recent_workout_tss": {tss}' in block
        # The synchronous readers share the same entry.
        ai_coach._get_context_parts_cached(MagicMock(), "ath-1")
    assert bio.call_count == profile.call_count == load.call_count == 1


def test_agentic_context_cache_respects_body_version():
    bio = MagicMock(side_effect=[{"n": 1}, {"n": 2}])
    versions = iter(["1", "1", "2"])
    with _turn_patches(MagicMock(return_value=[]), bio=bio), patch.object(
        ai_coach, "_data_version", side_effect=lambda _a: next(versions)
    ):
        for _ in range(3):
            ai_coach.asyncio.run(ai_coach._assemble_agentic_context_async(MagicMock(), "ath-1", "hi"))
    assert bio.call_count == 2


def test_calendar_skips_profile_lookup_when_offset_given():
    with patch.object(ai_coach, "_get_context_parts_cached") as parts:
        cal = ai_coach._athlete_local_calendar(MagicMock(), "ath-1", timezone_offset_min=-300)
    parts.assert_not_called()
    assert "current_local_date" in cal


def test_turn_does_not_refetch_profile_for_calendar():
    profile = MagicMock(return_value={"timezone_offset_min": 0})
    with _turn_patches(MagicMock(return_value=[]), profile=profile), patch.object(
        ai_coach._client.models, "generate_content", return_value=_response([_text_part("<response>ok</response>")])
    ):
        ai_coach.get_coach_response_agentic("ath-1", "hi", db=MagicMock(), conversation_id="conv-1")
    assert profile.call_count == 1


def test_expired_context_entries_are_evicted():
    with patch.object(ai_coach, "_CONTEXT_CACHE_MAX_ENTRIES", 4):
        now = ai_coach.time.time()
        for i in range(3):
            ai_coach._context_parts_cache[f"old-{i}"] = ({}, {}, {}, now - 1, None)
        ai_coach._store_context_parts("fresh", None, {}, {}, {})
        assert set(ai_coach._context_parts_cache) == {"fresh"}
        for i in range(6):
            ai_coach._store_context_parts(f"live-{i}", None, {}, {}, {})
        assert len(ai_coach._context_parts_cache) <= 4
        assert "live-5" in ai_coach._context_parts_cache


def test_prompt_file_read_once_across_turns(tmp_path):
    prompt = tmp_path / "coach.md"
    prompt.write_text("v1", encoding="utf-8")
    real_open = builtins.open
    reads: list[str] = []

    def counting_open(file, *a, **k):
        if str(file) == str(prompt):
            reads.append(str(file))
        return real_open(file, *a, **k)

    with patch.object(ai_coach.settings, "PROMPTS_DIR", tmp_path), patch.object(
        ai_coach.settings, "COACH_PROMPT_FILE", "coach.md"
    ), patch("builtins.open", side_effect=counting_open):
        assert [ai_coach.load_coach_instructions() for _ in range(5)] == ["v1"] * 5
        assert len(reads) == 1
        # An edit on disk is picked up on the next turn.
        prompt.write_text("version 2", encoding="utf-8")
        st = prompt.stat()
        os.utime(prompt, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        assert ai_coach.load_coach_instructions() == "version 2"
        assert len(reads) == 2
