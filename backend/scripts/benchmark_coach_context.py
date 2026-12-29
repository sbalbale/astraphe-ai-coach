"""Benchmark: what one agentic coach turn sends to the model and reads from the DB.

No live stack: the LLM client is mocked (it records each request and answers with a
5-hop tool loop), the DB is an in-memory fake that counts queries per table, and the
conversation has a 24-message history.

    cd backend && python scripts/benchmark_coach_context.py [--turns 2]
"""
from __future__ import annotations

import argparse
import builtins
import collections
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from google.genai import types  # noqa: E402

from app.services import ai_coach, coach_tools  # noqa: E402

HOPS = 5


class _Query:
    def __init__(self, db: "FakeDB", table: str):
        self.db, self.table = db, table

    def __getattr__(self, _name):
        return lambda *a, **k: self

    def execute(self):
        self.db.reads[self.table] += 1
        if self.table == "coach_messages":
            # Newest first, as the real query orders it. AI rows carry a realistic reply.
            rows = [
                {
                    "role": "user" if i % 2 == 0 else "ai",
                    "content": (f"Message {i}: " + "how should I structure my threshold block this week? " * 4)
                    if i % 2 == 0
                    else f"<response>Reply {i}: " + "Keep Tuesday at 2x20 at threshold, easy Wednesday. " * 8 + "</response>",
                    "image_urls": [],
                    "attachments": [],
                    "created_at": f"2026-12-{(i % 28) + 1:02d}T10:00:00Z",
                }
                for i in reversed(range(24))
            ]
            return SimpleNamespace(data=rows)
        return SimpleNamespace(data=[])


class FakeDB:
    def __init__(self):
        self.reads: collections.Counter[str] = collections.Counter()

    def table(self, name):
        return _Query(self, name)

    def rpc(self, *_a, **_k):
        return _Query(self, "rpc")


def _response(parts):
    return SimpleNamespace(
        candidates=[SimpleNamespace(content=SimpleNamespace(parts=parts), grounding_metadata=None)],
        text=None,
        usage_metadata=None,
    )


def _fc(i):
    fc = types.FunctionCall(name="get_recent_workouts", args={"limit": i + 1})
    return SimpleNamespace(text=None, function_call=fc, function_response=None, thought=False)


def _txt(t):
    return SimpleNamespace(text=t, function_call=None, function_response=None, thought=False)


def _request_chars(kwargs) -> int:
    cfg = kwargs.get("config")
    si = getattr(cfg, "system_instruction", "") or ""
    total = len(si if isinstance(si, str) else str(si))
    for c in kwargs.get("contents") or []:
        for p in getattr(c, "parts", None) or []:
            if getattr(p, "text", None):
                total += len(p.text)
            elif getattr(p, "function_response", None) is not None:
                total += len(str(p.function_response.response))
            elif getattr(p, "function_call", None) is not None:
                total += len(str(p.function_call.args))
    return total


def run(turns: int) -> None:
    db = FakeDB()
    requests: list[int] = []
    prompt_reads = 0
    real_open = builtins.open
    prompt_path = str(ai_coach.settings.PROMPTS_DIR / ai_coach.settings.COACH_PROMPT_FILE)

    def counting_open(file, *a, **k):
        nonlocal prompt_reads
        if str(file) == prompt_path:
            prompt_reads += 1
        return real_open(file, *a, **k)

    def fake_generate(**kwargs):
        requests.append(_request_chars(kwargs))
        hop = len(requests) - 1 - turn_start
        if hop < HOPS - 1:
            return _response([_fc(hop)])
        return _response([_txt("<response>Here is your week.</response>")])

    ai_coach._context_parts_cache.clear()
    ai_coach._coach_instructions_cache = None  # count the first read even if run() is called twice
    per_turn = []
    with patch.object(ai_coach._client.models, "generate_content", side_effect=fake_generate), patch.object(
        ai_coach, "chat_uses_openai", return_value=False
    ), patch.object(ai_coach.gemini_quota, "wait_for_slot"), patch.object(
        ai_coach, "_data_version", return_value="1"
    ), patch.object(ai_coach, "should_skip_rag_for_message", return_value=True), patch.dict(
        coach_tools.TOOL_HANDLERS, {"get_recent_workouts": lambda args, athlete_id, db: {"workouts": []}}
    ), patch("builtins.open", side_effect=counting_open):
        for _t in range(turns):
            turn_start = len(requests)
            before = sum(db.reads.values())
            msg_before = db.reads["coach_messages"]
            ai_coach.get_coach_response_agentic(
                "ath-bench", "what did I do on my long run?", db=db, conversation_id="conv-bench",
                timezone_offset_min=-300,
            )
            turn_reqs = requests[turn_start:]
            per_turn.append(
                {
                    "model_calls": len(turn_reqs),
                    "input_chars": sum(turn_reqs),
                    "approx_input_tokens": sum(turn_reqs) // 4,
                    "db_reads": sum(db.reads.values()) - before,
                    "history_reads": db.reads["coach_messages"] - msg_before,
                }
            )
    for i, t in enumerate(per_turn, 1):
        print(
            f"turn {i}: model_calls={t['model_calls']} input_chars={t['input_chars']} "
            f"approx_input_tokens={t['approx_input_tokens']} db_reads={t['db_reads']} "
            f"history_reads={t['history_reads']}"
        )
    print(f"prompt file reads over {turns} turns: {prompt_reads}")
    print("db reads by table (all turns):", dict(sorted(db.reads.items())))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--turns", type=int, default=2)
    run(ap.parse_args().turns)
