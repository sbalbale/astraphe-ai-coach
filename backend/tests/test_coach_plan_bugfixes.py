"""Regression tests for coach / plan bugs found in review (Dec 2026)."""
from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.services import ai_coach, coach_tools, plan_import
from app.services import coach_workout_data as cwd
from tests.test_ai_coach_agentic import _db_patches, _fc_part, _response, _text_part
from tests.test_coach_tools import MockCoachDB

# Wednesday 2026-05-20 (matches tests.test_ai_coach_agentic.CALENDAR).
CAL = {
    "current_local_date": "2026-05-20",
    "current_local_weekday": "Wednesday",
    "tomorrow_date": "2026-05-21",
    "tomorrow_weekday": "Thursday",
    "upcoming_weekdays": {
        "Wednesday": "2026-05-20",
        "Thursday": "2026-05-21",
        "Friday": "2026-05-22",
        "Saturday": "2026-05-23",
        "Sunday": "2026-05-24",
        "Monday": "2026-05-25",
        "Tuesday": "2026-05-26",
    },
}


# --- 1. relative dates ------------------------------------------------------------------


def _norm(args, message):
    return ai_coach._normalize_relative_tool_dates("schedule_workout", args, message=message, calendar=CAL)


def test_today_in_the_story_does_not_move_a_friday_session():
    msg = "My legs are toast today. Put an easy spin on Friday"
    assert _norm({"date": "2026-05-22", "sport": "bike"}, msg)["date"] == "2026-05-22"


def test_weekday_arg_matching_the_date_is_never_overridden():
    out = _norm({"date": "2026-05-22", "weekday": "Friday"}, "easy spin tomorrow")
    assert out["date"] == "2026-05-22"


def test_single_reference_still_corrects_a_wrong_date():
    out = _norm({"date": "2026-05-26", "weekday": "Thursday"}, "ride tomorrow")
    assert out["date"] == "2026-05-21"
    assert out["weekday"] == "Thursday"


def test_several_references_and_bad_date_uses_the_weekday_named():
    out = _norm({"date": "2026-05-01", "weekday": "Friday"}, "tired today, spin on Friday")
    assert out["date"] == "2026-05-22"


def test_several_references_and_bad_date_without_weekday_left_for_handler():
    args = {"date": "not-a-date"}
    assert _norm(args, "tired today, spin on Friday") == args


# --- 2. interval sets read as one rep -----------------------------------------------------


def test_check_sessions_reads_a_set_total_as_the_whole_set():
    raw = [{
        "date": "2027-01-05", "weekday": "Tuesday", "title": "Swim 17x100", "sport": "swim",
        "duration_minutes": 60, "focus_zone": "Endurance",
        "blocks": [
            {"name": "Warm up", "minutes": 10, "zone": 1, "repeat": 1},
            {"name": "17x100", "minutes": 38, "zone": 3, "repeat": 17},
            {"name": "Cool down", "minutes": 12, "zone": 1, "repeat": 1},
        ],
    }]
    ok, skipped, _ = plan_import.check_sessions(raw, date(2027, 1, 1), date(2027, 1, 31))
    assert not skipped
    assert ok[0]["duration_minutes"] == 60
    assert round(sum(b["duration_minutes"] for b in ok[0]["structure"])) == 60


def test_check_sessions_skips_blocks_far_longer_than_the_session():
    raw = [{
        "date": "2027-01-05", "weekday": "Tuesday", "title": "Swim", "sport": "swim",
        "duration_minutes": 30, "focus_zone": "Endurance",
        "blocks": [{"name": "Main", "minutes": 200, "zone": 2, "repeat": 1}],
    }]
    ok, skipped, _ = plan_import.check_sessions(raw, date(2027, 1, 1), date(2027, 1, 31))
    assert ok == []
    assert "far more than" in skipped[0]["reason"]


def test_schedule_workout_rejects_blocks_over_600_minutes_instead_of_truncating():
    db = MockCoachDB()
    out = coach_tools.handle_schedule_workout(
        {
            "duration_minutes": 60, "focus_zone": "Endurance", "sport": "swim",
            "date": (date.today() + timedelta(days=3)).isoformat(),
            "structure": [{"name": "Main", "duration_minutes": 38, "target_hr_zone": 2, "repeat": 17,
                           "sub_intervals": [{"name": "Work", "duration_minutes": 38, "target_hr_zone": 3}]}],
        },
        athlete_id="ath-1", db=db,  # type: ignore[arg-type]
    )
    if "error" not in out:  # the sanitiser may cap reps; then it must still be under 600
        assert out["workout_strict"]["duration_minutes"] <= 600
    out = coach_tools.handle_schedule_workout(
        {
            "duration_minutes": 60, "focus_zone": "Endurance", "sport": "swim",
            "date": (date.today() + timedelta(days=3)).isoformat(),
            "structure": [{"name": f"Rep {i}", "duration_minutes": 38, "target_hr_zone": 2} for i in range(17)],
        },
        athlete_id="ath-1", db=db,  # type: ignore[arg-type]
    )
    assert "600-minute limit" in out["error"]
    assert not [i for i in db.inserts if i[0] == "training_plans"]


# --- 3. deferred clear must not lose a session when scheduling fails -----------------------


class _Plans:
    def __init__(self, rows):
        self.rows = rows
        self.deleted: list[str] = []
        self.inserted: list[dict] = []

    def table(self, _name):
        return _PlansQuery(self)


class _PlansQuery:
    def __init__(self, store):
        self.s, self.mode, self.ids, self.payload = store, "select", None, None

    def select(self, *_a):
        return self

    def delete(self):
        self.mode = "delete"
        return self

    def insert(self, payload):
        self.mode, self.payload = "insert", payload
        return self

    def in_(self, col, vals):
        if col == "id":
            self.ids = list(vals)
        return self

    def eq(self, *_a):
        return self

    gte = lte = eq

    def order(self, *_a, **_k):
        return self

    def maybe_single(self):
        return self

    def execute(self):
        if self.mode == "delete":
            self.s.deleted += self.ids or []
            return SimpleNamespace(data=[{"id": i} for i in self.ids or []])
        if self.mode == "insert":
            self.s.inserted += list(self.payload)
            return SimpleNamespace(data=list(self.payload))
        return SimpleNamespace(data=self.s.rows)


def _run(message, script, db, handler):
    steps = iter(script)
    with _db_patches(), patch.object(
        ai_coach._client.models, "generate_content", side_effect=lambda **_k: next(steps)
    ), patch.dict(coach_tools.TOOL_HANDLERS, {
        "clear_training_plans": lambda a, i, d: {"status": "success"},
        "schedule_workouts": handler,
    }):
        return ai_coach.get_coach_response_agentic("ath-1", message, db=db)


def test_failed_reschedule_restores_the_cleared_session():
    old = {"id": "tue-strength", "planned_date": "2026-11-03", "sport": "strength", "title": "Gym", "status": "planned"}
    other = {"id": "wed-bike", "planned_date": "2026-11-04", "sport": "bike", "title": "Ride", "status": "planned"}
    db = _Plans([old, other])
    script = [
        _response([_fc_part("clear_training_plans", {"start_date": "2026-11-01", "end_date": "2026-11-30"})]),
        _response([_fc_part("schedule_workouts", {"workouts": [
            {"date": "2026-11-03", "sport": "gym"},
            {"date": "2026-11-04", "sport": "cycle"},
        ]})]),
        _response([_text_part("<response>Done.</response>")]),
    ]
    # Item 0 fails validation, item 1 is saved.
    handler = lambda a, i, d: {"scheduled": [{"date": "2026-11-04"}], "failed": [{"index": 0, "error": "bad"}]}  # noqa: E731
    _run("make tuesday a gym day and wednesday a ride", script, db, handler)
    assert set(db.deleted) == {"tue-strength", "wed-bike"}  # "cycle" now matches the saved "bike"
    assert [r["id"] for r in db.inserted] == ["tue-strength"]


# --- 4 / 5. update / delete only touch sessions still to do ---------------------------------


def _plans_db(rows):
    return SimpleNamespace(updates=[], deleted=[], rows=rows)


def test_update_refuses_a_done_session():
    done = {"id": "p1", "status": "done", "completed_workout_id": "w1", "planned_date": "2026-05-20", "title": "Ride"}
    with patch.object(cwd, "resolve_plan_row", return_value=done):
        out = cwd.update_planned_workout_sync(MagicMock(), "ath-1", {"plan_id": "p1", "structure": [{"a": 1}]})
    assert out["error"] == "plan_not_editable"


def test_moving_a_linked_session_unlinks_it():
    row = {"id": "p1", "status": "planned", "completed_workout_id": "w1", "planned_date": "2026-05-20",
           "dismissed_workout_ids": ["w0"]}
    db = MagicMock()
    db.table.return_value.update.return_value.eq.return_value.eq.return_value.execute.return_value = SimpleNamespace(data=[])
    with patch.object(cwd, "resolve_plan_row", return_value=row):
        out = cwd.update_planned_workout_sync(db, "ath-1", {"plan_id": "p1", "new_date": "2026-05-22"})
    assert out["status"] == "updated"
    sent = db.table.return_value.update.call_args[0][0]
    assert sent["completed_workout_id"] is None and sent["link_source"] is None
    assert sent["dismissed_workout_ids"] == ["w0", "w1"]


def test_delete_by_date_skips_done_history():
    rows = [{"id": "done", "status": "done", "sport": "run", "planned_date": "2026-05-20", "title": "Run"}]
    with patch.object(cwd, "query_planned_workouts", return_value=rows):
        out = cwd.delete_planned_workout_sync(MagicMock(), "ath-1", {"on_date": "2026-05-20"})
    assert out["error"] == "plan_not_editable"


def test_delete_by_date_with_several_matches_is_ambiguous():
    rows = [
        {"id": "a", "status": "planned", "sport": "run", "planned_date": "2026-05-20", "title": "AM"},
        {"id": "b", "status": "modified", "sport": "bike", "planned_date": "2026-05-20", "title": "PM"},
        {"id": "c", "status": "done", "sport": "swim", "planned_date": "2026-05-20", "title": "Swim"},
    ]
    db = MagicMock()
    with patch.object(cwd, "query_planned_workouts", return_value=rows):
        out = cwd.delete_planned_workout_sync(db, "ath-1", {"on_date": "2026-05-20"})
    assert out["error"] == "ambiguous_plan"
    assert [c["id"] for c in out["candidates"]] == ["a", "b"]
    db.table.return_value.delete.assert_not_called()


# --- 6. teaser dates are the athlete's local day ---------------------------------------------


def test_recent_workouts_teaser_uses_local_day():
    rows = [{"id": "w1", "sport": "run", "started_at": "2026-05-21T02:30:00+00:00", "tss": 50, "duration_seconds": 1800}]
    with patch.object(cwd, "query_workouts", return_value=rows), patch.object(
        cwd, "fetch_athlete_timezone_offset_min", return_value=-300
    ):
        teaser = cwd.recent_workouts_teaser(MagicMock(), "ath-1")
    assert teaser[0]["date"] == "2026-05-20"


# --- 7. coach reads the length the app shows ------------------------------------------------

_ROW = {
    "id": "p1", "planned_date": "2026-05-22", "sport": "bike", "title": "Cat 1", "status": "planned",
    "duration_min": 90, "target_tss": 99, "primary_zone": "Endurance",
    "structure": [{"name": "Main", "duration_minutes": 60, "target_hr_zone": 2}],
}


def test_compact_plan_row_uses_block_length():
    out = cwd._compact_plan_row(dict(_ROW), object(), "ath-1")
    assert out["duration_min"] == 60
    assert out["target_tss"] != 99


def test_calendar_now_note_uses_block_length():
    db = MagicMock()
    q = db.table.return_value.select.return_value.eq.return_value.gte.return_value.lte.return_value.order.return_value
    q.execute.return_value = SimpleNamespace(data=[dict(_ROW)])
    note = ai_coach._calendar_now_note(db, "ath-1", ["2026-05-22"])
    assert "(bike, 60 min)" in note


# --- 8. sport names ---------------------------------------------------------------------------


def test_plan_sport_matches_schedule_normalizer():
    for raw, want in [("cycle", "bike"), ("jogging", "run"), ("stretch", "mobility"), ("stretching", "mobility")]:
        assert ai_coach._plan_sport(raw) == want


# --- 9. prescription table follows the saved blocks -------------------------------------------


def test_schedule_workout_rebuilds_table_from_retimed_blocks():
    db = MockCoachDB()
    out = coach_tools.handle_schedule_workout(
        {
            "duration_minutes": 60, "focus_zone": "Endurance", "sport": "bike",
            "date": (date.today() + timedelta(days=3)).isoformat(),
            "markdown_notes": "Keep it easy.\n\n| Phase | Duration | Intensity | Target |\n| :--- | :---: | :---: | :--- |\n| Main | 60 min | Z2 | steady |",
            "structure": [{"name": "Main", "duration_minutes": 45, "target_hr_zone": 2}],
        },
        athlete_id="ath-1", db=db,  # type: ignore[arg-type]
    )
    assert "error" not in out
    desc = [r for n, r in db.inserts if n == "training_plans"][0]["description"]
    assert desc.startswith("Keep it easy.")
    assert "60 min" not in desc and "45" in desc


def test_prescription_table_keeps_sets_apart():
    s = [{"name": "Warmup", "duration_minutes": 8, "target_hr_zone": 1}]
    s += [{"name": f"Work {i}/3", "duration_minutes": 1, "target_hr_zone": 2} for i in range(1, 4)]
    for i in range(1, 5):
        s.append({"name": f"Work {i}/4", "duration_minutes": 3, "target_hr_zone": 3})
        if i < 4:
            s.append({"name": f"Recovery {i}/3", "duration_minutes": 0.25, "target_hr_zone": 1})
    table = coach_tools.prescription_table(s)
    assert "3 x 1:00 min | Z2" in table.replace("1 min", "1:00 min")
    assert "4 x 3" in table and "Recovery" not in table
