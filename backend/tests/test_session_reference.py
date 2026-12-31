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
        {"id": "dec3", "athlete_id": "a", "planned_date": "2026-12-03", "sport": "row", "status": "done",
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


def _read_today():
    return _response([_fc_part("list_planned_workouts", {"start_date": "2026-12-15", "end_date": "2026-12-15"})])


@pytest.mark.parametrize("wrong", [
    [{"name": "Block", "duration_minutes": 26, **W227}, {"name": "Rest", "duration_minutes": 3}, {"name": "Block", "duration_minutes": 26, **W227}],
    _tank(W227, swap=False),  # 47 min, no erg swap
    _tank(W227),  # right lengths, but 81% FTP where the original was threshold
])
def test_each_wrong_rebuild_is_sent_back_and_corrected(wrong):
    db = _db()
    text, seen = _turn(db, ASK, [
        _read_today(),
        _rebuild(wrong),
        _say("Done, rebuilt to match December 3rd."),
        _response([_fc_part("copy_planned_workout", {"source_date": "2026-12-03", "target_date": "2026-12-15"})]),
        _say("Today is now the December 3rd session."),
    ])
    assert "does NOT match 2026-12-03" in seen[3]
    assert text == "Today is now the December 3rd session."
    assert _plan(db, "dec15")["structure"] == _plan(db, "dec3")["structure"]


def test_a_false_match_never_reaches_the_athlete_unmarked():
    db = _db()
    text, _ = _turn(db, ASK, [
        _read_today(), _rebuild(_tank(W227)), _say("It matches block for block."), _say("It matches block for block."),
    ])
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
        _read_today(), _rebuild(_tank(W227)), _say("Same blocks, at 81%."), _say("Same blocks as the 3rd, at 81% FTP instead of threshold."),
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
    with patch.object(cwd, "fetch_stream_row_columns", return_value=row), patch.object(
        cwd, "fetch_workout_by_id", return_value={"id": "w3", "source": "garmin"}
    ):
        out = cwd.slice_stream_window(object(), "a", "w3", start_offset_min=0, end_offset_min=60, metrics=["power"])  # type: ignore[arg-type]
    m = out["metrics"]["power"]
    assert m["seconds_per_point"] == 30.0 and len(m["points"]) == 108
    assert m["points"][:7] == [None, 250.0, 250.0, 250.0, 100.0, 100.0, 250.0]


def test_the_prompt_says_read_first():
    assert "# Read The Data Before You Coach" in ai_coach.load_coach_instructions()


# --- review fixes (prod-model runs, 2026-12-15) ---------------------------------------------


BLOCKS45 = [{"name": "Main", "duration_minutes": 45, "target_hr_zone": 4}]


def test_a_held_edit_is_not_reported_as_saved():
    """The held edit saved nothing; "Done" must not go out as if it had (no disclaimer before)."""
    db = _db()
    before = copy.deepcopy(_plan(db, "dec15"))
    text, _ = _turn(db, "make tonight's tank 45 min", [
        _rebuild(BLOCKS45), _say("Done, I've trimmed tonight to 45 min."), _say("Done, I've trimmed tonight to 45 min."),
    ])
    assert _plan(db, "dec15")["structure"] == before["structure"]
    assert ai_coach._UNSAVED_CLAIM_DISCLAIMER in text


def test_every_blind_edit_in_one_hop_is_held():
    db = _db()
    db.plans.append({**copy.deepcopy(_plan(db, "dec15")), "id": "dec16", "planned_date": "2026-12-16"})
    before = {p: copy.deepcopy(_plan(db, p)["structure"]) for p in ("dec15", "dec16")}
    _turn(db, "make tonight and tomorrow 45 min", [
        _response([_fc_part("update_planned_workout", {"plan_id": "dec15", "structure": BLOCKS45}),
                   _fc_part("update_planned_workout", {"plan_id": "dec16", "structure": BLOCKS45})]),
        _say("Both are 45 min now."), _say("Both are 45 min now."),
    ])
    assert {p: _plan(db, p)["structure"] for p in before} == before


def test_an_empty_read_does_not_count_as_reading():
    db = _db()
    db.workouts = []
    _, seen = _turn(db, "how did my erg go?", [
        _response([_fc_part("list_workouts", {"start_date": "2020-01-01", "end_date": "2020-01-02"})]),
        _say("You held 227W on the 6x2."),
        _response([_fc_part("list_workouts", {"limit": 1})]),
        _say("I couldn't find that erg."),
    ])
    assert any("did not read any session" in s for s in seen)


def test_copy_onto_a_day_nobody_named_is_held():
    """Prod model: "Same as December 4th" copied that swim onto tomorrow and said done."""
    db = _db()
    text, seen = _turn(db, "Same as December 3rd", [
        _response([_fc_part("copy_planned_workout", {"source_date": "2026-12-03", "target_date": "2026-12-17"})]),
        _say("Which day should I put it on?"),
    ])
    assert len(db.plans) == 2 and text == "Which day should I put it on?"


@pytest.mark.parametrize("message,target", [
    ("Same as December 3rd", "2026-12-15"),  # today has a row session to replace
    ("put the Dec 3 session on Thursday", "2026-12-17"),
    ("copy Dec 3 to tomorrow", "2026-12-16"),
    ("same as the 3rd on 12/18", "2026-12-18"),
])
def test_copy_onto_a_named_day_or_todays_session_goes_through(message, target):
    db = _db()
    _turn(db, message, [
        _response([_fc_part("copy_planned_workout", {"source_date": "2026-12-03", "target_date": target})]),
        _say("Done."),
    ])
    assert any(p["planned_date"] == target and p["structure"] == _plan(db, "dec3")["structure"] for p in db.plans)


def test_a_requested_change_that_was_never_made_is_caught():
    """Prod model: copied unchanged and said "adjusted to 52 minutes as requested"."""
    db = _db()
    copy_call = _response([_fc_part("copy_planned_workout", {"source_date": "2026-12-03", "target_date": "2026-12-15"})])
    text, seen = _turn(db, "Make today the same as the 3rd but 10 minutes shorter", [
        copy_call, _say("Done, 10 minutes shorter."), _say("Done, 10 minutes shorter."),
    ])
    assert "WITH a change" in seen[2] and "Don't copy it again" in seen[2]
    assert "the change you asked for wasn't saved" in text


def test_a_requested_change_is_not_nudged_back_to_a_copy():
    db = _db()
    shorter = _tank(Z4)[:-2]  # last rep and rest dropped
    _, seen = _turn(db, "Make today the same as the 3rd but 3 minutes shorter", [
        _response([_fc_part("copy_planned_workout", {"source_date": "2026-12-03", "target_date": "2026-12-15"})]),
        _rebuild(shorter), _say("Copied, then 3 minutes off."),
    ])
    assert not any("call copy_planned_workout now" in s or "WITH a change" in s for s in seen)


@pytest.mark.parametrize("message,expected", [
    ("the 2nd half felt heavy", []),
    ("the 1st 10 minutes were rough", []),
    ("the 4th quarter", []),
    ("since the 1st of the month", []),
    ("how did the 3rd go", ["2026-12-03"]),
])
def test_ordinary_phrases_are_not_dates(message, expected):
    assert [d.isoformat() for d in sr.referenced_past_dates(message, TODAY)] == expected


@pytest.mark.parametrize("message", ["repeat Dec 3", "copy Dec 3 to today", "make it like Dec 3", "mirror the 3rd"])
def test_more_ways_to_ask_for_a_match(message):
    assert sr.template_date(message, TODAY) == date(2026, 12, 3)


@pytest.mark.parametrize("message,expected", [
    ("same as the 3rd, no more mistakes", False),
    ("match Dec 3 exactly please", False),
    ("same as the 3rd but 10 min shorter", True),
    ("same as Dec 3 and cut the swap", True),
    ("same as Dec 3 at 85%", True),
    ("same as Dec 3, add a rep", True),
])
def test_what_counts_as_asking_for_a_change(message, expected):
    assert sr.wants_changes(message) is expected


@pytest.mark.parametrize("message,reply,expected", [
    ("how did my run go", "You held 4:30 min/km on the reps.", True),
    ("how did my erg go", "Splits held at 1:52 splits through rep 6.", True),
    ("how was the ride", "HR averaged 165 bpm.", True),
    ("i ran out of time", "Try 3x10 min next time", False),
])
def test_session_figures_detection(message, reply, expected):
    assert ai_coach._unread_session_figures(message, reply) is expected


def _with_team_lift(db):
    lift = {"sport": "strength", "status": "planned", "title": "Team ST", "primary_zone": "Recovery", "description": "",
            "duration_min": 60, "target_tss": 20, "athlete_id": "a",
            "structure": [{"name": "Lift", "duration_minutes": 60, "target_hr_zone": 1}]}
    db.plans += [{**copy.deepcopy(lift), "id": "lift3", "planned_date": "2026-12-03", "status": "done"},
                 {**copy.deepcopy(lift), "id": "lift15", "planned_date": "2026-12-15"}]
    return db


def test_a_recurring_session_does_not_mask_a_wrong_rebuild():
    """Prod data: Dec 3 and Dec 15 both hold the same team lift, identical without being touched."""
    db = _with_team_lift(_db())
    text, _ = _turn(db, ASK, [
        _read_today(), _rebuild(_tank(W227)), _say("It matches block for block."), _say("It matches block for block."),
    ])
    assert "isn't identical to Dec 3" in text


def test_a_recurring_session_is_not_taken_for_an_unmade_change():
    """Prod model: the shortened tank was flagged "still identical" because of the untouched lift."""
    db = _with_team_lift(_db())
    text, seen = _turn(db, "Make today the same as the 3rd but 3 minutes shorter", [
        _response([_fc_part("copy_planned_workout", {"source_date": "2026-12-03", "target_date": "2026-12-15", "sport": "row"})]),
        _rebuild(_tank(Z4)[:-2]), _say("Copied, then 3 minutes off."),
    ])
    assert text == "Copied, then 3 minutes off."
