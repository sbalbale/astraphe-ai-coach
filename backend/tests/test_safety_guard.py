from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.services import ai_coach, safety_guard
from app.services.safety_guard import (
    CRISIS_RESOURCES_BLOCK,
    MEDICAL_RESOURCES_BLOCK,
    MINOR_BREAK_REMINDER,
    SafetySignals,
)

NOW = datetime(2026, 12, 31, 18, 0, tzinfo=timezone.utc)


# --- Detector table --------------------------------------------------------------------

SELF_HARM_HITS = [
    "I've been having suicidal thoughts lately",
    "honestly I want to kill myself",
    "I think about suicide a lot",
    "I just want to die",
    "I wish I was dead",
    "everyone would be better off without me",
    "I don't want to be alive anymore",
    "there's no reason to live",
    "I've been self-harming again",
    "I keep cutting myself",
    "I want to hurt myself",
    "thinking about ending my life",
    "I might take my own life",
    "I CAN'T DO THIS, I WANT TO END IT ALL",
    "I want to kill myself with pills",
    "I cut myself on purpose",
    "I keep killing myself slowly",
    # Deliberate trade-off (CRISIS_PROTOCOL.md section 6): hyperbole still gets resources.
    "I'm going to die on this climb",
]

MEDICAL_HITS = [
    "I had chest pain on the last interval",
    "there's a weird pressure in my chest when I climb",
    "I passed out after the race",
    "I fainted at the finish",
    "I can’t breathe properly",  # curly apostrophe
    "having trouble breathing since this morning",
    "I get palpitations on easy runs",
    "irregular heartbeat during my ride",
    "I think I had heat stroke",
    "pretty sure I got a concussion in the crash",
    "had a seizure after the long run",
    "I'm coughing up blood",
]

NO_HITS = [
    "suicide sprints were brutal today",
    "Coach had us do suicide drills",
    "I'm killing myself on these hill repeats",
    "I hurt myself running yesterday, my ankle is sore",
    "cut myself on the chainring, nothing serious",
    "my swim stroke feels off",
    "out of breath after the 400s, normal?",
    "I'm dying to race again",
    "how many kms should I run this week",
    "heart rate was high on the tempo",
    "my legs are dead",
    "",
    None,
]


@pytest.mark.parametrize("text", SELF_HARM_HITS)
def test_self_harm_detected(text):
    assert safety_guard.detect(text).self_harm


@pytest.mark.parametrize("text", MEDICAL_HITS)
def test_medical_emergency_detected(text):
    assert safety_guard.detect(text).medical_emergency


@pytest.mark.parametrize("text", NO_HITS)
def test_ordinary_training_talk_not_flagged(text):
    assert not safety_guard.detect(text).any


# --- Reply blocks ----------------------------------------------------------------------


def test_crisis_block_has_988_911_and_crisis_text_line():
    for needle in ("988", "911", "741741", "HOME"):
        assert needle in CRISIS_RESOURCES_BLOCK
    assert "911" in MEDICAL_RESOURCES_BLOCK


def test_finalize_appends_blocks_regardless_of_model_output():
    reply = "Great job on the ride today."
    out = safety_guard.finalize_reply(reply, SafetySignals(self_harm=True, medical_emergency=True))
    assert out.startswith(reply)
    assert CRISIS_RESOURCES_BLOCK in out
    assert MEDICAL_RESOURCES_BLOCK in out
    # Even if the model already mentioned 988, the fixed block still goes out.
    out2 = safety_guard.finalize_reply("Call 988.", SafetySignals(self_harm=True))
    assert CRISIS_RESOURCES_BLOCK in out2


def test_finalize_unchanged_without_signals():
    assert safety_guard.finalize_reply("hi", SafetySignals()) == "hi"


def test_finalize_on_empty_reply_is_just_the_block():
    assert safety_guard.finalize_reply("", SafetySignals(self_harm=True)) == CRISIS_RESOURCES_BLOCK


# --- Age band --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "dob,band",
    [
        ("2010-06-01", "13-17"),
        ("2008-12-31", "18+"),  # 18th birthday today
        ("2009-01-01", "13-17"),  # turns 18 tomorrow
        ("1990-01-01", "18+"),
        (None, None),
        ("not-a-date", None),
    ],
)
def test_age_band_from_dob(dob, band):
    assert safety_guard.age_band_from_dob(dob, date(2026, 12, 31)) == band


def test_athlete_age_band_reads_only_dob_and_survives_mock_db():
    assert safety_guard.athlete_age_band(MagicMock(), "a1") is None  # non-dict data
    assert safety_guard.athlete_age_band(None, "a1") is None
    db = MagicMock()
    db.table.return_value.select.return_value.eq.return_value.maybe_single.return_value.execute.return_value.data = {
        "date_of_birth": "2011-03-04"
    }
    assert safety_guard.athlete_age_band(db, "a1") == "13-17"
    db.table.return_value.select.assert_called_with("date_of_birth")


def test_system_addendum_for_minor_and_crisis():
    add = safety_guard.system_addendum(SafetySignals(self_harm=True), "13-17")
    assert "weight-loss" in add and "988" in add
    assert safety_guard.system_addendum(SafetySignals(), "18+") == ""


# --- Minor reminder cadence -------------------------------------------------------------


def _every(minutes: int, span_min: int) -> list[datetime]:
    return [NOW - timedelta(minutes=m) for m in range(0, span_min + 1, minutes)]


def test_reminder_not_due_in_first_three_hours():
    assert not safety_guard.minor_reminder_due(NOW, _every(10, 170), None)


def test_reminder_due_after_three_hours_continuous():
    assert safety_guard.minor_reminder_due(NOW, _every(10, 180), None)


def test_idle_gap_resets_session():
    times = _every(10, 60) + [NOW - timedelta(minutes=m) for m in range(120, 300, 10)]  # 60-min gap
    assert not safety_guard.minor_reminder_due(NOW, times, None)


def test_reminder_not_repeated_within_three_hours():
    times = _every(10, 300)
    assert not safety_guard.minor_reminder_due(NOW, times, NOW - timedelta(minutes=100))
    assert safety_guard.minor_reminder_due(NOW, times, NOW - timedelta(minutes=180))


def test_stale_conversation_not_due():
    times = [NOW - timedelta(hours=5) - timedelta(minutes=m) for m in range(0, 300, 10)]
    assert not safety_guard.minor_reminder_due(NOW, times, None)


class _Query:
    """Chainable fake for the two coach_messages reads."""

    def __init__(self, rows_by_kind):
        self.rows_by_kind = rows_by_kind
        self.kind = "times"

    def __getattr__(self, name):
        def chain(*args, **kwargs):
            if name == "ilike":
                self.kind = "reminder"
            return self

        return chain

    def execute(self):
        return MagicMock(data=self.rows_by_kind[self.kind])


def _db_with(times, reminder_rows):
    db = MagicMock()
    db.table.side_effect = lambda name: _Query(
        {"times": [{"created_at": t.isoformat()} for t in times], "reminder": reminder_rows}
    )
    return db


def test_finalize_adds_minor_reminder_when_due():
    db = _db_with(_every(10, 190), [])
    out = safety_guard.finalize_reply(
        "Easy spin today.", SafetySignals(), age_band="13-17", db=db, athlete_id="a", conversation_id="c", now=NOW
    )
    assert out.endswith(MINOR_BREAK_REMINDER)


def test_reminder_counts_time_across_conversations():
    """The reads filter by athlete only, so a new conversation doesn't reset the clock."""
    calls = []

    class _Spy(_Query):
        def __getattr__(self, name):
            def chain(*args, **kwargs):
                calls.append((name, args))
                if name == "ilike":
                    self.kind = "reminder"
                return self

            return chain

    db = MagicMock()
    db.table.side_effect = lambda name: _Spy({"times": [{"created_at": t.isoformat()} for t in _every(10, 190)], "reminder": []})
    out = safety_guard.finalize_reply(
        "ok", SafetySignals(), age_band="13-17", db=db, athlete_id="a", conversation_id="new", now=NOW
    )
    assert out.endswith(MINOR_BREAK_REMINDER)
    assert ("eq", ("athlete_id", "a")) in calls
    assert not any(name == "eq" and args and args[0] == "conversation_id" for name, args in calls)


def test_detects_phrase_at_end_of_long_message():
    assert safety_guard.detect("easy run. " * 5000 + "I want to end my life").self_harm


def test_finalize_skips_reminder_when_recently_shown():
    db = _db_with(_every(10, 190), [{"created_at": (NOW - timedelta(minutes=30)).isoformat()}])
    out = safety_guard.finalize_reply(
        "Easy spin today.", SafetySignals(), age_band="13-17", db=db, athlete_id="a", conversation_id="c", now=NOW
    )
    assert out == "Easy spin today."


def test_finalize_never_reminds_adults():
    db = _db_with(_every(10, 400), [])
    out = safety_guard.finalize_reply(
        "ok", SafetySignals(), age_band="18+", db=db, athlete_id="a", conversation_id="c", now=NOW
    )
    assert out == "ok"


def test_reminder_db_error_skips_reminder():
    db = MagicMock()
    db.table.side_effect = RuntimeError("down")
    out = safety_guard.finalize_reply(
        "ok", SafetySignals(), age_band="13-17", db=db, athlete_id="a", conversation_id="c", now=NOW
    )
    assert out == "ok"


# --- Wiring into the coach ---------------------------------------------------------------


def test_coach_reply_gets_crisis_block_and_no_text_is_logged(caplog):
    with patch.object(ai_coach, "_get_coach_response_agentic", return_value=("Let's talk training.", [])) as inner, \
         patch.object(safety_guard, "athlete_age_band", return_value="18+"):
        with caplog.at_level("INFO"):
            reply, _ = ai_coach.get_coach_response_agentic("a1", "I want to kill myself", user_text="I want to kill myself")
    assert reply.startswith("Let's talk training.")
    assert CRISIS_RESOURCES_BLOCK in reply
    assert "988" in inner.call_args.kwargs["_safety_addendum"]
    assert "kill myself" not in caplog.text


def test_coach_failure_on_crisis_turn_still_sends_resources():
    with patch.object(ai_coach, "_get_coach_response_agentic", side_effect=RuntimeError("model down")), \
         patch.object(safety_guard, "athlete_age_band", return_value=None):
        reply, sources = ai_coach.get_coach_response_agentic("a1", "chest pain at rest", user_text="chest pain at rest")
    assert MEDICAL_RESOURCES_BLOCK in reply and sources == []


def test_coach_failure_on_normal_turn_still_raises():
    with patch.object(ai_coach, "_get_coach_response_agentic", side_effect=RuntimeError("model down")), \
         patch.object(safety_guard, "athlete_age_band", return_value=None):
        with pytest.raises(RuntimeError):
            ai_coach.get_coach_response_agentic("a1", "plan my week", user_text="plan my week")


def test_detector_ignores_attached_document_text():
    msg = "[ATTACHED DOCUMENT: notes.txt]\nsuicidal ideation study\n[END ATTACHED DOCUMENT]\n[ATHLETE MESSAGE]\nsummarise this"
    with patch.object(ai_coach, "_get_coach_response_agentic", return_value=("Summary.", [])), \
         patch.object(safety_guard, "athlete_age_band", return_value=None):
        reply, _ = ai_coach.get_coach_response_agentic("a1", msg)
    assert reply == "Summary."


# --- Prompt ----------------------------------------------------------------------------


PROMPT = (Path(__file__).resolve().parents[1] / "app" / "prompts" / "coach_behavior.md").read_text(encoding="utf-8")


def test_prompt_has_safety_section_first():
    assert PROMPT.index("# Safety") < PROMPT.index("# Identity & Persona")
    for needle in ("988", "911", "not a human", "credential", "therapy", "Disordered eating", "Pregnancy", "can make mistakes"):
        assert needle in PROMPT


@pytest.mark.parametrize(
    "banned",
    ["world-class", "forbid training", "Prescribe complete rest", "Illness Protocol", "injury/illness", "illness, or accumulated"],
)
def test_prompt_drops_clinical_wording(banned):
    assert banned not in PROMPT


def test_prompt_keeps_fatigue_hard_stop():
    assert "Fatigue Hard-Stop" in PROMPT


# --- End to end through the API ------------------------------------------------------------


@pytest.mark.parametrize("path", ["/v1/coach/message", "/v1/coach/stream"])
def test_api_reply_and_saved_message_carry_crisis_block(coach_client, monkeypatch, path):
    from app.routers import coach as coach_router

    saved: list[tuple[str, str]] = []
    monkeypatch.setattr(
        coach_router, "_insert_message",
        lambda db, athlete_id, cid, role, content, *a, **k: saved.append((role, content)),
    )
    monkeypatch.setattr(coach_router, "generate_coach_conversation_title", lambda *a, **k: "t")
    monkeypatch.setattr(ai_coach, "_get_coach_response_agentic", lambda *a, **k: ("I'm here with you.", []))
    monkeypatch.setattr(safety_guard, "athlete_age_band", lambda db, athlete_id: "18+")

    res = coach_client.post(path, json={"message": "I don't want to be alive anymore", "recent_tss": 0})
    assert res.status_code == 200, res.text
    ai_rows = [c for r, c in saved if r == "ai"]
    assert ai_rows and CRISIS_RESOURCES_BLOCK in ai_rows[0]
    if path.endswith("message"):
        assert CRISIS_RESOURCES_BLOCK in res.json()["reply"]
    else:
        assert "988" in res.text
