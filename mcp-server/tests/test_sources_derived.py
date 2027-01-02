"""Garmin-derived data over MCP (astraphe_mcp/sources.py): scores computed from blocked
inputs, the PMC, workout summaries and load projections must not carry a blocked
provider's data, and pass through unchanged once that provider is shared."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import numpy as np
import pytest

from astraphe_mcp.tools._call import call_handler


@pytest.fixture(autouse=True)
def _athlete_tz(fake_authenticated_call):
    # UTC athlete, so local days equal UTC days.
    fake_authenticated_call._table_seeds["athletes"][0]["timezone_offset_min"] = 0


def _share_garmin(db, monkeypatch):
    db._table_seeds["mcp_connection_settings"] = [
        {"client_id": "test-client", "share_whoop": False, "share_garmin": True, "share_memories": False}
    ]
    monkeypatch.setattr("astraphe_mcp.sources.settings.GARMIN_MCP_APPROVED", True)


def _workout(wid: str, source: str, started_at: str, tss: float = 40.0, **extra) -> dict:
    return {
        "id": wid, "sport": "run", "title": f"{source} run", "started_at": started_at,
        "duration_seconds": 3600, "tss": tss, "source": source, "primary_source": source, **extra,
    }


def _garmin(wid: str, started_at: str, tss: float = 100.0) -> dict:
    return _workout(wid, "garmin", started_at, tss, garmin_activity_id=7, sport="ride")


def _bio_row(**overrides) -> dict:
    row = {
        "date": "2026-08-10", "hrv_rmssd": 55, "resting_hr": 48, "spo2_pct": None, "skin_temp_deviation_c": None,
        "sleep_duration_min": 420, "sleep_score": 81, "recovery_score": 70, "readiness_score": 66,
        "strain_score": 9.5,
        "metric_sources": {
            "hrv_rmssd": "healthkit", "resting_hr": "healthkit", "sleep_duration_min": "healthkit",
            "sleep_score": "astraphe", "recovery_score": "astraphe", "readiness_score": "astraphe",
            "strain_score": "astraphe",
        },
        "hrv_source": "healthkit",
    }
    row.update(overrides)
    return row


SCORES = ("sleep_score", "recovery_score", "readiness_score", "strain_score")


async def _bio_day(date_str: str = "2026-08-10") -> dict:
    return (await call_handler("get_biometrics_for_dates", {"dates": [date_str]}))["days"][0]


# --- 1. biometrics scores ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_scores_from_allowed_inputs_are_kept(fake_authenticated_call):
    fake_authenticated_call._table_seeds["biometrics"] = [_bio_row()]
    fake_authenticated_call._table_seeds["workouts"] = [_workout("w1", "healthkit", "2026-08-10T07:00:00Z")]
    day = await _bio_day()
    assert "withheld" not in day
    assert [day[f] for f in SCORES] == [81, 70, 66, 9.5]


@pytest.mark.asyncio
async def test_scores_from_garmin_sleep_are_withheld(fake_authenticated_call, monkeypatch):
    sources = {**_bio_row()["metric_sources"], "sleep_deep_pct": "garmin"}
    fake_authenticated_call._table_seeds["biometrics"] = [_bio_row(metric_sources=sources)]
    day = await _bio_day()
    # sleep -> sleep, recovery and readiness; strain doesn't use sleep.
    assert set(day["withheld"]) == {"sleep_score", "recovery_score", "readiness_score"}
    assert day["strain_score"] == 9.5 and day["sleep_duration_min"] == 420

    _share_garmin(fake_authenticated_call, monkeypatch)
    day = await _bio_day()
    assert "withheld" not in day and day["sleep_score"] == 81


@pytest.mark.asyncio
async def test_legacy_garmin_hrv_source_withholds_recovery(fake_authenticated_call):
    sources = {k: v for k, v in _bio_row()["metric_sources"].items() if k != "hrv_rmssd"}
    fake_authenticated_call._table_seeds["biometrics"] = [_bio_row(metric_sources=sources, hrv_source="garmin")]
    day = await _bio_day()
    # The row has a Garmin value, so the server-side check counts it for the night as well.
    assert set(day["withheld"]) == {"hrv_rmssd", "sleep_score", "recovery_score", "readiness_score"}


@pytest.mark.asyncio
async def test_garmin_skin_temp_withholds_scores_but_not_strain(fake_authenticated_call):
    sources = {**_bio_row()["metric_sources"], "skin_temp": "garmin"}
    fake_authenticated_call._table_seeds["biometrics"] = [_bio_row(metric_sources=sources)]
    day = await _bio_day()
    # Biometrics rows are checked whole: a Garmin value on the row withholds every score
    # that reads the row (strain doesn't).
    assert day["withheld"] == ["sleep_score", "recovery_score", "readiness_score"]


@pytest.mark.asyncio
async def test_garmin_workout_before_the_sleep_window_withholds_recovery_and_readiness(
    fake_authenticated_call, monkeypatch
):
    """70 days back: outside sleep debt's 60-day chain, inside the PMC (ATL/CTL)."""
    fake_authenticated_call._table_seeds["biometrics"] = [_bio_row()]
    fake_authenticated_call._table_seeds["workouts"] = [_garmin("g1", "2026-06-01T07:00:00Z")]
    day = await _bio_day()
    assert day["withheld"] == ["recovery_score", "readiness_score"]
    assert day["strain_score"] == 9.5 and day["sleep_score"] == 81

    _share_garmin(fake_authenticated_call, monkeypatch)
    assert "withheld" not in await _bio_day()


@pytest.mark.asyncio
async def test_old_garmin_workout_in_the_ctl_window_withholds_recovery(fake_authenticated_call):
    """The PMC is rebuilt from the whole history (CTL seeded from its first 42 days), so a
    blocked workout from long before still feeds recovery (ATL) and readiness (CTL - ATL)."""
    fake_authenticated_call._table_seeds["biometrics"] = [_bio_row()]
    fake_authenticated_call._table_seeds["workouts"] = [_garmin("g1", "2025-03-01T07:00:00Z")]
    day = await _bio_day()
    assert day["withheld"] == ["recovery_score", "readiness_score"]


@pytest.mark.asyncio
async def test_blocked_workout_after_the_day_is_ignored(fake_authenticated_call):
    fake_authenticated_call._table_seeds["biometrics"] = [_bio_row()]
    fake_authenticated_call._table_seeds["workouts"] = [_garmin("g1", "2026-08-20T07:00:00Z")]
    assert "withheld" not in await _bio_day()


@pytest.mark.asyncio
async def test_garmin_workout_that_day_withholds_strain(fake_authenticated_call, monkeypatch):
    fake_authenticated_call._table_seeds["biometrics"] = [_bio_row()]
    fake_authenticated_call._table_seeds["workouts"] = [_garmin("g1", "2026-08-10T18:00:00Z")]
    day = await _bio_day()
    assert set(day["withheld"]) == set(SCORES)

    _share_garmin(fake_authenticated_call, monkeypatch)
    assert "withheld" not in await _bio_day()


@pytest.mark.asyncio
async def test_garmin_all_day_heart_rate_withholds_strain(fake_authenticated_call, monkeypatch):
    fake_authenticated_call._table_seeds["biometrics"] = [_bio_row()]
    fake_authenticated_call._table_seeds["heart_rate_series"] = [
        {"athlete_id": "x", "date": "2026-08-10", "source": "garmin"},
    ]
    day = await _bio_day()
    # Strain reads the day's heart rate; the day's strain feeds the next nights' sleep need,
    # so the server-side check withholds the night-based scores too.
    assert set(day["withheld"]) == set(SCORES)

    _share_garmin(fake_authenticated_call, monkeypatch)
    assert "withheld" not in await _bio_day()


def _rpc_answer(db, monkeypatch, answer, seen=None):
    """Replace the fake's mcp_score_inputs_blocked (the definer function) with `answer`."""
    from types import SimpleNamespace

    real = db.rpc

    def rpc(name, params=None, *a, **k):
        if name != "mcp_score_inputs_blocked":
            return real(name, params, *a, **k)
        if seen is not None:
            seen.append(params)
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=answer))

    monkeypatch.setattr(db, "rpc", rpc)


def _flags(day="2026-08-10", **blocked) -> dict:
    row = {"day": day, "sleep_blocked": False, "recovery_blocked": False,
           "readiness_blocked": False, "strain_blocked": False}
    row.update(blocked)
    return row


@pytest.mark.asyncio
async def test_score_check_failure_withholds_every_score(fake_authenticated_call, monkeypatch):
    fake_authenticated_call._table_seeds["biometrics"] = [_bio_row()]
    _rpc_answer(fake_authenticated_call, monkeypatch, RuntimeError("function does not exist"))
    day = await _bio_day()
    assert set(day["withheld"]) == set(SCORES)
    assert day["hrv_rmssd"] == 55 and day["sleep_duration_min"] == 420  # raw values stay


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (None, set(SCORES)),
        ({"sleep_blocked": False}, set(SCORES)),
        ([], set(SCORES)),  # the day is missing from the answer
        ([_flags(day="2026-08-11")], set(SCORES)),
        ([_flags(strain_blocked=None)], {"strain_score"}),  # anything but an explicit false withholds
    ],
)
async def test_unexpected_score_check_answer_withholds(fake_authenticated_call, monkeypatch, answer, expected):
    fake_authenticated_call._table_seeds["biometrics"] = [_bio_row()]
    _rpc_answer(fake_authenticated_call, monkeypatch, answer)
    day = await _bio_day()
    assert set(day["withheld"]) == expected


@pytest.mark.asyncio
async def test_blocked_heart_rate_hidden_by_rls_still_withholds(fake_authenticated_call, monkeypatch):
    """Under RLS the client token sees no Garmin heart_rate_series (or workouts): the
    decision comes from the definer function, not from rows the token can read."""
    fake_authenticated_call._table_seeds["biometrics"] = [_bio_row()]
    real_table = fake_authenticated_call.table

    def table(name):
        if name in ("heart_rate_series", "workouts", "sleep_periods"):
            raise AssertionError(f"{name} read with the client token")
        return real_table(name)

    monkeypatch.setattr(fake_authenticated_call, "table", table)
    seen: list = []
    _rpc_answer(
        fake_authenticated_call, monkeypatch,
        [_flags(sleep_blocked=True, recovery_blocked=True, readiness_blocked=True, strain_blocked=True)], seen,
    )
    day = await _bio_day()
    assert set(day["withheld"]) == set(SCORES)
    assert seen == [{"p_dates": ["2026-08-10"], "p_blocked": ["garmin", "strava", "whoop"]}]


@pytest.mark.asyncio
async def test_baseline_hrv_from_blocked_provider_withholds(fake_authenticated_call, monkeypatch):
    """Today's row is all HealthKit; a Garmin HRV 3 weeks back is in the 42-day baseline."""
    fake_authenticated_call._table_seeds["biometrics"] = [
        _bio_row(),
        _bio_row(date="2026-07-20", metric_sources={"hrv_rmssd": "garmin"}, hrv_source="garmin"),
    ]
    day = await _bio_day()
    assert day["withheld"] == ["sleep_score", "recovery_score", "readiness_score"]
    assert day["hrv_rmssd"] == 55 and day["strain_score"] == 9.5

    _share_garmin(fake_authenticated_call, monkeypatch)
    assert "withheld" not in await _bio_day()


@pytest.mark.asyncio
async def test_blocked_sleep_in_the_debt_window_withholds_night_scores(fake_authenticated_call):
    fake_authenticated_call._table_seeds["biometrics"] = [_bio_row()]
    fake_authenticated_call._table_seeds["sleep_periods"] = [{"date": "2026-06-21", "source": "garmin"}]
    day = await _bio_day()
    assert day["withheld"] == ["sleep_score", "recovery_score", "readiness_score"]
    fake_authenticated_call._table_seeds["sleep_periods"] = [{"date": "2026-06-05", "source": "garmin"}]
    assert "withheld" not in await _bio_day()  # 66 days back: outside every window


@pytest.mark.asyncio
async def test_hr_detected_workout_from_blocked_heart_rate_withholds_load_scores(fake_authenticated_call):
    fake_authenticated_call._table_seeds["biometrics"] = [_bio_row()]
    fake_authenticated_call._table_seeds["heart_rate_series"] = [{"date": "2026-03-02", "source": "whoop"}]
    fake_authenticated_call._table_seeds["workouts"] = [_workout("d1", "hr_detected", "2026-03-02T09:00:00Z")]
    day = await _bio_day()
    assert day["withheld"] == ["recovery_score", "readiness_score"]


@pytest.mark.asyncio
async def test_scores_of_unblocked_user_pass_through_without_withheld(fake_authenticated_call, monkeypatch):
    fake_authenticated_call._table_seeds["biometrics"] = [_bio_row()]
    _rpc_answer(fake_authenticated_call, monkeypatch, [_flags()])
    day = await _bio_day()
    assert "withheld" not in day and [day[f] for f in SCORES] == [81, 70, 66, 9.5]


@pytest.mark.asyncio
async def test_no_score_check_without_scores(fake_authenticated_call, monkeypatch):
    fake_authenticated_call._table_seeds["biometrics"] = [
        _bio_row(sleep_score=None, recovery_score=None, readiness_score=None, strain_score=None)
    ]
    seen: list = []
    _rpc_answer(fake_authenticated_call, monkeypatch, RuntimeError("unused"), seen)
    day = await _bio_day()
    assert seen == [] and "withheld" not in day


# --- 2. training load series ------------------------------------------------------------

TSS_HISTORY = [
    {"date": "2026-08-01", "daily_tss": 40.0, "ctl": 1.0, "atl": 5.0, "tsb": -4.0},
    {"date": "2026-08-02", "daily_tss": 100.0, "ctl": 3.3, "atl": 17.2, "tsb": -13.9},
    {"date": "2026-08-03", "daily_tss": 0.0, "ctl": 3.2, "atl": 15.0, "tsb": -11.8},
]


def _seed_load(db):
    db._table_seeds["tss_history"] = [dict(r) for r in TSS_HISTORY]
    db._table_seeds["workouts"] = [
        _workout("m1", "manual", "2026-08-01T07:00:00Z", 40.0),
        _garmin("g1", "2026-08-02T07:00:00Z", 100.0),
    ]


@pytest.mark.asyncio
async def test_training_load_rebuilt_without_garmin(fake_authenticated_call):
    _seed_load(fake_authenticated_call)
    out = await call_handler("get_training_load_series", {"start_date": "2026-08-01", "end_date": "2026-08-03"})
    assert out["start_date"] == "2026-08-01" and out["end_date"] == "2026-08-03" and out["count"] == 3
    assert [r["date"] for r in out["series"]] == ["2026-08-01", "2026-08-02", "2026-08-03"]
    assert [r["daily_tss"] for r in out["series"]] == [40.0, 0.0, 0.0]

    today = datetime.now(timezone.utc).date()
    tss = np.array([40.0] + [0.0] * (today - date(2026, 8, 1)).days)
    from app.services.algorithms import compute_atl, compute_ctl

    ctl, atl = compute_ctl(tss), compute_atl(tss)
    for i, row in enumerate(out["series"]):
        assert row["ctl"] == round(float(ctl[i]), 2)
        assert row["atl"] == round(float(atl[i]), 2)
        assert row["tsb"] == round(float(ctl[i] - atl[i]), 2)


@pytest.mark.asyncio
async def test_training_load_unchanged_when_garmin_shared(fake_authenticated_call, monkeypatch):
    _seed_load(fake_authenticated_call)
    _share_garmin(fake_authenticated_call, monkeypatch)
    out = await call_handler("get_training_load_series", {"start_date": "2026-08-01", "end_date": "2026-08-03"})
    assert out["series"] == TSS_HISTORY


@pytest.mark.asyncio
async def test_training_load_unchanged_without_blocked_workouts(fake_authenticated_call):
    fake_authenticated_call._table_seeds["tss_history"] = [dict(r) for r in TSS_HISTORY]
    fake_authenticated_call._table_seeds["workouts"] = [_workout("m1", "manual", "2026-08-01T07:00:00Z")]
    out = await call_handler("get_training_load_series", {"start_date": "2026-08-01", "end_date": "2026-08-03"})
    assert out["series"] == TSS_HISTORY


@pytest.mark.asyncio
async def test_training_load_rebuilt_when_rls_hides_history(fake_authenticated_call, monkeypatch):
    """Client token under RLS: blocked workouts and tss_history are invisible; rebuild from
    the workouts it can see."""
    from types import SimpleNamespace

    fake_authenticated_call._table_seeds["tss_history"] = []
    fake_authenticated_call._table_seeds["workouts"] = [_workout("m1", "manual", "2026-08-01T07:00:00Z", 40.0)]
    monkeypatch.setattr(
        fake_authenticated_call, "rpc",
        lambda *a, **k: SimpleNamespace(execute=lambda: SimpleNamespace(data=True)),
    )
    out = await call_handler("get_training_load_series", {"start_date": "2026-08-01", "end_date": "2026-08-02"})
    assert [r["daily_tss"] for r in out["series"]] == [40.0, 0.0]


@pytest.mark.asyncio
async def test_training_load_query_failure_fails_closed(fake_authenticated_call, monkeypatch):
    _seed_load(fake_authenticated_call)
    real_table = fake_authenticated_call.table

    def table(name):
        if name == "workouts":
            raise RuntimeError("boom")
        return real_table(name)

    monkeypatch.setattr(fake_authenticated_call, "table", table)
    out = await call_handler("get_training_load_series", {"start_date": "2026-08-01", "end_date": "2026-08-03"})
    assert out == {"error": "tss_history_query_failed"}


# --- 3. summarize_workouts --------------------------------------------------------------


def _recent(days_ago: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).replace(microsecond=0).isoformat()


@pytest.mark.asyncio
async def test_summary_totals_exclude_garmin(fake_authenticated_call, monkeypatch):
    fake_authenticated_call._table_seeds["workouts"] = [
        _workout("m1", "manual", _recent(1), 40.0),
        # Garmin only by garmin_activity_id, which the list columns don't carry.
        _workout("g1", "healthkit", _recent(2), 150.0, garmin_activity_id=9, sport="ride"),
    ]
    out = await call_handler("summarize_workouts", {"period": "week"})
    assert out["workout_count"] == 1
    assert out["total_tss"] == 40.0
    assert out["total_hours"] == 1.0
    assert out["sport_mix"] == {"run": 1}
    assert out["hardest_session"]["id"] == "m1"

    _share_garmin(fake_authenticated_call, monkeypatch)
    out = await call_handler("summarize_workouts", {"period": "week"})
    assert out["workout_count"] == 2 and out["total_tss"] == 190.0
    assert out["sport_mix"] == {"run": 1, "ride": 1}
    assert out["hardest_session"]["id"] == "g1"


# --- 4. simulate_training_impact --------------------------------------------------------


def _sim_args() -> dict:
    target = (datetime.now(timezone.utc) + timedelta(days=3)).date().isoformat()
    return {"target_tss": 80, "target_date": target}


@pytest.mark.asyncio
async def test_simulation_refused_with_recent_garmin_load(fake_authenticated_call, monkeypatch):
    fake_authenticated_call._table_seeds["workouts"] = [_garmin("g1", _recent(10))]
    out = await call_handler("simulate_training_impact", _sim_args())
    assert out["error"] == "data_not_shared"
    assert "Profile > Connected AI apps" in out["message"] and "Garmin" in out["message"]

    _share_garmin(fake_authenticated_call, monkeypatch)
    out = await call_handler("simulate_training_impact", _sim_args())
    assert out.get("error") != "data_not_shared"


@pytest.mark.asyncio
async def test_simulation_allowed_with_old_garmin_load(fake_authenticated_call):
    fake_authenticated_call._table_seeds["workouts"] = [
        _garmin("g1", _recent(200)),
        _workout("m1", "manual", _recent(5)),
    ]
    out = await call_handler("simulate_training_impact", _sim_args())
    assert out.get("error") != "data_not_shared"


def _hidden_history(db, monkeypatch, rpc_log=None):
    """RLS as a client token sees it: an old blocked workout hides all of tss_history and
    mcp_load_history_hidden() says so (the fake has no RLS)."""
    from types import SimpleNamespace

    real = db.rpc

    def rpc(name, params=None, *a, **k):
        if rpc_log is not None:
            rpc_log.append((name, params))
        if name == "mcp_load_history_hidden":
            return SimpleNamespace(execute=lambda: SimpleNamespace(data=True))
        return real(name, params, *a, **k)

    monkeypatch.setattr(db, "rpc", rpc)
    db._table_seeds["tss_history"] = []


@pytest.mark.asyncio
async def test_simulation_with_only_old_garmin_load_is_answered_from_allowed_workouts(
    fake_authenticated_call, monkeypatch
):
    # The old Garmin workout hides tss_history (all history) but is outside the 120 days the
    # projection reads: the tool answers, from a PMC rebuilt without it.
    db = fake_authenticated_call
    calls: list = []
    _hidden_history(db, monkeypatch, calls)
    db._table_seeds["workouts"] = [
        _garmin("g1", _recent(200), 500.0),
        *[_workout(f"m{i}", "manual", _recent(i), 60.0) for i in range(1, 30)],
    ]
    out = await call_handler("simulate_training_impact", _sim_args())
    assert out.get("error") is None, out
    # Built from the allowed runs (~60 TSS a day for a month), not from an empty history.
    assert out["projected_ctl"] > 20
    assert [n for n, _ in calls].count("mcp_load_blocked_since") == 1
    [(_, params)] = [c for c in calls if c[0] == "mcp_load_blocked_since"]
    assert params["p_blocked"] == ["garmin", "strava", "whoop"]
    since = datetime.fromisoformat(params["p_since"])
    assert timedelta(days=120) < datetime.now(timezone.utc) - since < timedelta(days=125)


@pytest.mark.asyncio
async def test_simulation_refused_when_recent_blocked_load_is_hidden_by_rls(fake_authenticated_call, monkeypatch):
    # The blocked workout is invisible to the token; only the definer function sees it.
    db = fake_authenticated_call
    from astraphe_mcp import sources

    real_fetch = sources._fetch_workouts
    monkeypatch.setattr(
        sources, "_fetch_workouts",
        lambda *a, **k: [r for r in real_fetch(*a, **k) if r.get("source") != "garmin"],
    )
    db._table_seeds["workouts"] = [_garmin("g1", _recent(30)), _workout("m1", "manual", _recent(5))]
    out = await call_handler("simulate_training_impact", _sim_args())
    assert out["error"] == "data_not_shared"


@pytest.mark.asyncio
async def test_simulation_fails_closed_when_the_load_check_fails(fake_authenticated_call, monkeypatch):
    db = fake_authenticated_call
    real = db.rpc

    def rpc(name, params=None, *a, **k):
        if name == "mcp_load_blocked_since":
            raise RuntimeError("PGRST202")
        return real(name, params, *a, **k)

    monkeypatch.setattr(db, "rpc", rpc)
    db._table_seeds["workouts"] = [_workout("m1", "manual", _recent(5))]
    out = await call_handler("simulate_training_impact", _sim_args())
    assert out["error"] == "data_not_shared"


@pytest.mark.asyncio
async def test_training_load_rebuild_reads_a_bounded_window(fake_authenticated_call, monkeypatch):
    """The rebuild doesn't page the whole history: only a warm-up window before start_date."""
    from astraphe_mcp import sources

    _seed_load(fake_authenticated_call)
    fake_authenticated_call._table_seeds["workouts"].append(_workout("ancient", "manual", "2020-01-01T07:00:00Z", 500.0))
    seen = {}
    real = sources._fetch_workouts

    def spy(db, athlete_id, columns, *, since, until):
        seen["since"] = since
        return real(db, athlete_id, columns, since=since, until=until)

    monkeypatch.setattr(sources, "_fetch_workouts", spy)
    out = await call_handler("get_training_load_series", {"start_date": "2026-08-01", "end_date": "2026-08-03"})
    assert seen["since"] == datetime(2026, 8, 1, tzinfo=timezone.utc) - timedelta(days=sources._PMC_WARMUP_DAYS)
    assert [r["daily_tss"] for r in out["series"]] == [40.0, 0.0, 0.0]
