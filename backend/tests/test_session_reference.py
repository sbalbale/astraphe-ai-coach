"""'Same as December 3rd': the coach copies the real session, or is caught (prod, 2026-12-15)."""
from __future__ import annotations

import copy
from datetime import date
from unittest.mock import patch

import pytest

from app.services import ai_coach, coach_tools, session_reference as sr
from app.services import coach_workout_data as cwd
from tests.test_ai_coach_agentic import _db_patches, _fc_part, _response, _text_part
from tests.test_coach_workout_tools import WorkoutMockDB, _WTable

TODAY = date(2026, 12, 15)
CAL = {
    "current_local_date": "2026-12-15", "current_local_weekday": "Tuesday",
    "current_local_datetime": "2026-12-15T15:20:00",
    "tomorrow_date": "2026-12-16", "tomorrow_weekday": "Wednesday",
    "upcoming_weekdays": {"Tuesday": "2026-12-15", "Wednesday": "2026-12-16", "Thursday": "2026-12-17"},
}
ASK = "The tank session for today is going to be the same workout as on December 3rd so can you make the edits to the plan for today?"


def _set(reps, target):
    return {"name": "Main Set", "repeat": reps, "sub_intervals": [
        {"name": "Work", "duration_minutes": 2, **target},
        {"name": "Recovery", "duration_minutes": 1, "target_hr_zone": 1},
    ]}


def _tank(target, swap=True):
    """5' warmup, 6x2'/1' static, 5' erg swap, 8x2'/1' dynamic."""
    return coach_tools._sanitize_workout_structure([
        {"name": "Warmup", "duration_minutes": 5, "target_hr_zone": 2, "description": "Easy paddling"},
        _set(6, target),
        *([{"name": "Erg swap", "duration_minutes": 5, "target_hr_zone": 1}] if swap else []),
        _set(8, target),
    ])


Z4, W227 = {"target_hr_zone": 4}, {"target_power_percent_ftp": 81}


class _Table(_WTable):
    def insert(self, row):
        saved = {**row, "id": f"new-{len(self._db.plans)}"}
        self._db.plans.append(saved)
        self._update_payload = {}
        self._filters = [("id", saved["id"])]
        return self


class DB(WorkoutMockDB):
    def table(self, name):
        return _Table(self, name)


def _db():
    db = DB()
    db.plans = [
        {"id": "dec3", "athlete_id": "a", "planned_date": "2026-12-03", "sport": "row", "status": "completed",
         "title": "Team Tank Session – AT (6x2 static + 8x2 dynamic)", "primary_zone": "Threshold",
         "description": "Tank notes", "duration_min": 52, "target_tss": 58, "structure": _tank(Z4)},
        {"id": "dec15", "athlete_id": "a", "planned_date": "2026-12-15", "sport": "row", "status": "planned",
         "title": "Team Tank Session", "primary_zone": "Threshold", "description": "", "duration_min": 60,
         "target_tss": 70, "structure": [{"name": "Main", "duration_minutes": 60, "target_hr_zone": 4}]},
    ]
    return db


def _plan(db, pid):
    return next(p for p in db.plans if p["id"] == pid)


def _turn(db, message, replies):
    seen = []

    def gen(*_a, contents=None, **_k):
        seen.append("\n".join(getattr(p, "text", None) or "" for c in contents for p in c.parts))
        return replies[len(seen) - 1]

    with _db_patches(), patch.object(ai_coach, "_athlete_local_calendar", return_value=dict(CAL)), patch.object(
        sr, "athlete_local_date", return_value=TODAY
    ), patch.object(ai_coach._client.models, "generate_content", side_effect=gen):
        text, _ = ai_coach.get_coach_response_agentic("a", message, db=db)
    return text, seen


def _say(text):
    return _response([_text_part(f"<response>{text}</response>")])


# --- which day the athlete means -----------------------------------------------------------


@pytest.mark.parametrize("message,expected", [
    (ASK, ["2026-12-03"]),
    ("How the hell did you get 2x26' for 12/3? It was 6x2'/1'r on static then 8x2'/1'r dynamic", ["2026-12-03"]),
    ("I want the exact same block structure as the 3rd", ["2026-12-03"]),
    ("like 3 Dec, or the 2nd of December", ["2026-12-03", "2026-12-02"]),
    ("what was 2026-12-01", ["2026-12-01"]),
    ("same as yesterday", ["2026-12-14"]),
    ("repeat last Tuesday and last Thursday", ["2026-12-08", "2026-12-10"]),
    ("same as Nov. 30", ["2026-11-30"]),
    ("put it on the 20th", []),  # still to come
    ("the 3rd rep was rough", []),
    ("rate 24/26/24/26, felt 8/10 effort", []),
    ("2026-13-45 and Feb 31", []),
    ("", []),
])
def test_referenced_past_dates(message, expected):
    assert [d.isoformat() for d in sr.referenced_past_dates(message, TODAY)] == expected


@pytest.mark.parametrize("message,expected", [
    (ASK, date(2026, 12, 3)),
    ("I want the exact same block structure as the 3rd look at how it was organized and match it perfectly", date(2026, 12, 3)),
    ("match Dec 3", date(2026, 12, 3)),
    ("copy the session from last Thursday", date(2026, 12, 10)),
    ("What was the planned workout on the 3rd", None),
    ("I was sick on the 3rd, make today easy", None),
    ("same as the 3rd or same as the 5th", None),
])
def test_template_date(message, expected):
    assert sr.template_date(message, TODAY) == expected


# --- the tool ------------------------------------------------------------------------------


def _copy(db, **args):
    with patch.object(sr, "athlete_local_date", return_value=TODAY):
        return coach_tools.TOOL_HANDLERS["copy_planned_workout"](args, "a", db)


def test_copy_replaces_todays_session_block_for_block():
    db = _db()
    before = copy.deepcopy(_plan(db, "dec3"))
    out = _copy(db, source_date="2026-12-03", target_date="2026-12-15")
    today = _plan(db, "dec15")
    assert out["status"] == "copied" and out["replaced"] == "Team Tank Session"
    assert today["structure"] == before["structure"] and len(today["structure"]) == 30
    assert (today["duration_min"], today["target_tss"]) == (52, 58)  # what the app shows for Dec 3
    assert (today["title"], today["description"]) == (before["title"], "Tank notes")
    assert _plan(db, "dec3") == before and len(db.plans) == 2


def test_copy_adds_when_the_day_is_free_or_asked_to_keep():
    db = _db()
    assert _copy(db, source_date="2026-12-03", target_date="2026-12-17", sport="rowing")["replaced"] is None
    _copy(db, source_plan_id="dec3", target_date="2026-12-15", keep_existing=True)
    assert len(db.plans) == 4 and _plan(db, "dec15")["title"] == "Team Tank Session"


def test_copy_refuses_instead_of_guessing():
    db = _db()
    snapshot = copy.deepcopy(db.plans)
    assert "past" in _copy(db, source_date="2026-12-15", target_date="2026-12-03")["error"]  # swapped
    assert _copy(db, source_date="2026-12-04", target_date="2026-12-15")["error"] == "source_not_found"
    assert _copy(db, source_plan_id="nope", target_date="2026-12-15")["error"] == "source_not_found"
    assert "required" in _copy(db, target_date="2026-12-15")["error"]
    assert "invalid date" in _copy(db, source_date="2026-12-03", target_date="soon")["error"]
    assert "same session" in _copy(db, source_plan_id="dec15", target_plan_id="dec15", target_date="2026-12-15")["error"]
    assert _copy(db, source_date="2026-12-03", target_plan_id="dec3", target_date="2026-12-15")["error"] == "target_not_editable"
    assert "not on target_date" in _copy(db, source_date="2026-12-03", target_plan_id="dec15", target_date="2026-12-16")["error"]
    assert db.plans == snapshot
    db.plans.append({**copy.deepcopy(snapshot[1]), "id": "dec15b"})
    out = _copy(db, source_date="2026-12-03", target_date="2026-12-15")
    assert out["error"] == "ambiguous_target" and len(out["candidates"]) == 2
    assert _copy(db, source_date="2026-12-03", target_date="2026-12-15", target_plan_id="dec15b")["status"] == "copied"


# --- the whole turn ------------------------------------------------------------------------


def test_first_message_shows_the_model_the_real_session():
    db = _db()
    text, seen = _turn(db, ASK, [
        _response([_fc_part("copy_planned_workout", {"source_date": "2026-12-03", "target_date": "2026-12-15"})]),
        _say("Today now matches December 3rd."),
    ])
    assert "Thursday 2026-12-03" in seen[0] and "30 blocks, 52 min, 58 TSS" in seen[0]
    assert "6 x 2:00 min / 1:00 min easy" in seen[0] and "8 x 2:00 min / 1:00 min easy" in seen[0]
    assert "Erg swap" in seen[0]
    assert text == "Today now matches December 3rd."


def _rebuild(structure):
    return _response([_fc_part("update_planned_workout", {"plan_id": "dec15", "structure": structure})])


@pytest.mark.parametrize("wrong", [
    [{"name": "Block", "duration_minutes": 26, **W227}, {"name": "Rest", "duration_minutes": 3}, {"name": "Block", "duration_minutes": 26, **W227}],
    _tank(W227, swap=False),  # 47 min, no erg swap
    _tank(W227),  # right lengths, but 81% FTP where the original was threshold
])
def test_each_wrong_rebuild_is_sent_back_and_corrected(wrong):
    db = _db()
    text, seen = _turn(db, ASK, [
        _rebuild(wrong),
        _say("Done, rebuilt to match December 3rd."),
        _response([_fc_part("copy_planned_workout", {"source_date": "2026-12-03", "target_date": "2026-12-15"})]),
        _say("Today is now the December 3rd session."),
    ])
    assert "does NOT match 2026-12-03" in seen[2]
    assert text == "Today is now the December 3rd session."
    assert _plan(db, "dec15")["structure"] == _plan(db, "dec3")["structure"]


def test_a_false_match_never_reaches_the_athlete_unmarked():
    db = _db()
    text, _ = _turn(db, ASK, [_rebuild(_tank(W227)), _say("It matches block for block."), _say("It matches block for block.")])
    assert "isn't identical to Dec 3" in text
    assert "30 blocks, 52 min, 58 TSS; this one is 30 blocks, 52 min, 44 TSS" in text


def test_false_match_is_marked_when_tool_rounds_run_out():
    db = _db()
    with patch.object(ai_coach, "_wrap_up_after_tool_budget", return_value="It matches."):
        text, _ = _turn(db, ASK, [_rebuild(_tank(W227))] * 10)
    assert text.startswith("It matches.") and "isn't identical to Dec 3" in text


def test_requested_changes_are_not_flagged_to_the_athlete():
    db = _db()
    text, _ = _turn(db, "Make today the same as the 3rd but at 81% FTP", [
        _rebuild(_tank(W227)), _say("Same blocks, at 81%."), _say("Same blocks as the 3rd, at 81% FTP instead of threshold."),
    ])
    assert "isn't identical" not in text


def test_day_without_a_plan_is_said_plainly():
    db = _db()
    assert "No planned session is saved" in (sr.referenced_sessions_note(db, "a", "same as Dec 4", TODAY) or "")
    assert sr.referenced_sessions_note(db, "a", "easy ride tomorrow", TODAY) is None


# --- what the server did with the rebuilds ---------------------------------------------------


def test_coach_interval_sets_fold_to_one_row_each():
    """Prod: 'the server expanded every repeat into its own row' (30 rows)."""
    table = coach_tools.prescription_table(_tank(Z4))
    assert len(table.splitlines()) == 2 + 4


def test_reps_that_differ_are_listed_not_folded():
    s = _tank(Z4)
    s[3]["description"] = "26 spm"
    table = coach_tools.prescription_table(s)
    assert "6 x" not in table and "26 spm" in table and "8 x 2:00 min" in table


def test_update_expands_repeats_like_schedule_does():
    """Saved as sent, 6x and 8x counted for nothing: 10 min instead of 52."""
    db = _db()
    raw = [{"name": "Warmup", "duration_minutes": 5}, _set(6, Z4), {"name": "Swap", "duration_minutes": 5}, _set(8, Z4)]
    out = cwd.update_planned_workout_sync(db, "a", {"plan_id": "dec15", "structure": raw})
    assert out["plan"]["duration_min"] == 52 and len(out["plan"]["structure"]) == 30


def test_update_by_plan_id_reports_the_day_it_changed():
    assert ai_coach._dates_touched({"plan_id": "x"}, {"plan": {"planned_date": "2026-12-15"}}) == ["2026-12-15"]


def test_the_model_is_told_past_plans_are_readable():
    decls = {d.name: d for t in coach_tools.TOOLS for d in (t.function_declarations or [])}
    assert "past or future" in decls["list_planned_workouts"].description
    assert "copy_planned_workout" in decls
    assert "copy_planned_workout" in ai_coach.load_coach_instructions()


# --- reading before answering ----------------------------------------------------------------


def _workout():
    return {"id": "w3", "athlete_id": "a", "sport": "row", "title": "Tank", "started_at": "2026-12-03T21:00:00+00:00",
            "duration_seconds": 3114, "avg_power_w": 251, "avg_hr": 166}


def test_named_day_brings_the_recorded_workout_too():
    db = _db()
    db.workouts = [_workout()]
    note = sr.referenced_sessions_note(db, "a", "how did the 3rd go", TODAY) or ""
    assert '"avg_power_w": 251' in note and "PLANNED:" in note and "RECORDED:" in note


def test_session_figures_without_a_read_are_sent_back_to_read():
    db = _db()
    db.workouts = [_workout()]
    configs = []
    replies = [_say("You held 227W across 2 x 20 min, nicely controlled."),
               _response([_fc_part("list_workouts", {"limit": 1})]),
               _say("You averaged 251W including the rests.")]

    def gen(*_a, config=None, **_k):
        configs.append(config)
        return replies[len(configs) - 1]

    with _db_patches(), patch.object(ai_coach, "_athlete_local_calendar", return_value=dict(CAL)), patch.object(
        ai_coach._client.models, "generate_content", side_effect=gen
    ):
        text, _ = ai_coach.get_coach_response_agentic("a", "How was my last erg?", db=db)
    assert text == "You averaged 251W including the rests."
    forced = {d.name for t in configs[1].tools for d in t.function_declarations}
    assert forced == set(ai_coach._SESSION_READ_TOOLS)  # can only read, not write
    assert len(configs[2].tools) == len(configs[0].tools)


@pytest.mark.parametrize("message,reply", [
    ("How was my sleep?", "7h 29m, and HRV is up."),
    ("Should I do my session today?", "Yes, you are recovered and fresh."),
    ("thanks!", "Next up is 6 x 2 min."),
])
def test_ordinary_replies_are_not_sent_back(message, reply):
    assert not ai_coach._unread_session_figures(message, reply)


def test_blind_edit_gets_the_current_blocks_instead_of_saving():
    db = _db()
    before = copy.deepcopy(_plan(db, "dec15"))
    blocks = [{"name": "Main", "duration_minutes": 45, "target_hr_zone": 4}]
    states = []

    def gen(*_a, **_k):
        states.append(copy.deepcopy(_plan(db, "dec15")["structure"]))
        return [_rebuild(blocks), _rebuild(blocks), _say("Trimmed to 45 min.")][len(states) - 1]

    with _db_patches(), patch.object(ai_coach, "_athlete_local_calendar", return_value=dict(CAL)), patch.object(
        ai_coach._client.models, "generate_content", side_effect=gen
    ):
        ai_coach.get_coach_response_agentic("a", "make tonight 45 min", db=db)
    assert states[1] == before["structure"]  # first call saved nothing
    assert _plan(db, "dec15")["duration_min"] == 45


def test_whole_session_streams_in_one_call_keep_their_place_in_time():
    power = ([250.0] * 120 + [100.0] * 60) * 18  # 54 min of 2' on / 1' off
    power[0:30] = [None] * 30  # a dropout must not shift the rest
    row = {"time_series": {"power": power, "watts": power}, "resolution_seconds": 1}
    with patch.object(cwd, "fetch_stream_row_columns", return_value=row):
        out = cwd.slice_stream_window(object(), "a", "w3", start_offset_min=0, end_offset_min=60, metrics=["power"])  # type: ignore[arg-type]
    m = out["metrics"]["power"]
    assert m["seconds_per_point"] == 30.0 and len(m["points"]) == 108
    assert m["points"][:7] == [None, 250.0, 250.0, 250.0, 100.0, 100.0, 250.0]


def test_the_prompt_says_read_first():
    assert "# Read The Data Before You Coach" in ai_coach.load_coach_instructions()
