"""Regression tests for the sleep / recovery / readiness / PMC / strain computation fixes."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.services import processing
from app.services.algorithms import compute_readiness_score, compute_recovery_score, compute_sleep_score
from app.services.day_strain import drop_cross_source_duplicates, workouts_strain_parts
from app.services.hr_anchors import plausible_rhr_values, rhr_is_plausible
from tests.test_process_and_save_biometrics import _BioDb, _default_responses, _payload


def _run(payload, **overrides):
    db = _BioDb(_default_responses(**overrides))
    processing.process_and_save_biometrics(payload, "a", db, skip_pmc_recalc=True)
    return db, db.upserts["biometrics"][0]


# 1. Stage percentages are shares of time asleep ------------------------------------------


def _period(**kw):
    base = {
        "started_at": "2026-05-19T22:00:00Z",
        "ended_at": "2026-05-20T06:00:00Z",
        "source": "garmin",
    }
    base.update(kw)
    return base


def test_stage_minutes_are_taken_of_time_asleep_not_in_bed():
    # 480 in bed, 25% awake -> 360 asleep; 10% deep + 15% REM of 360 = 25% restorative,
    # under the 30% line. Taken of time in bed it read as 30% and skipped the penalty.
    period = _period(in_bed_min=480, duration_min=360, awake_pct=25.0, deep_pct=10.0, rem_pct=15.0, light_pct=75.0)
    _, row = _run(_payload(source="garmin"), sleep_periods=[SimpleNamespace(data=[period])])
    need = row["sleep_need_min"]
    assert row["sleep_score"] == compute_sleep_score(360, need, 0.15 * 360, 0.10 * 360, 120)
    assert row["sleep_score"] < compute_sleep_score(360, need, 0.15 * 480, 0.10 * 480, 120)


def test_stage_percentages_are_weighted_by_asleep_minutes():
    a = _period(in_bed_min=300, awake_pct=0.0, deep_pct=20.0, rem_pct=20.0, light_pct=60.0)
    b = _period(in_bed_min=200, awake_pct=50.0, deep_pct=0.0, rem_pct=20.0, light_pct=80.0)
    _, row = _run(_payload(source="garmin"), sleep_periods=[SimpleNamespace(data=[a, b])])
    # Asleep 300 and 100: deep = (20*300 + 0*100) / 400 = 15 (by time in bed it was 12).
    assert row["sleep_deep_pct"] == 15.0


# 2. Baseline uses the merged HRV / RHR; neutral without history --------------------------


def _history(n_days, hrv=60.0, rhr=50):
    return [
        {"date": (date(2026, 5, 20) - timedelta(days=i)).isoformat(), "resting_hr": rhr + (i % 3), "hrv_rmssd": hrv + (i % 4), "skin_temp": None}
        for i in range(n_days, 0, -1)
    ]


def test_recovery_does_not_depend_on_webhook_order():
    history = _history(10)
    stored = {"hrv_rmssd": 45.0, "resting_hr": 52, "metric_sources": {"hrv_rmssd": "whoop", "resting_hr": "whoop"}}
    # Sleep-only webhook arriving after the recovery one: the stored HRV is today's.
    _, after_sleep = _run(
        _payload(sleep_duration_min=480),
        biometrics=[SimpleNamespace(data=None), SimpleNamespace(data=history), SimpleNamespace(data=stored)],
    )
    # The recovery webhook arriving after the sleep one: the same night is stored.
    stored_night = {"sleep_duration_min": 480, "sleep_in_bed_min": 480, "metric_sources": {"sleep_duration_min": "whoop"}}
    _, after_hrv = _run(
        _payload(hrv_rmssd=45.0, resting_hr=52),
        biometrics=[SimpleNamespace(data=None), SimpleNamespace(data=history), SimpleNamespace(data=stored_night)],
    )
    assert after_sleep["recovery_score"] == after_hrv["recovery_score"]


def test_first_day_without_history_is_neutral_not_collapsed():
    _, low = _run(_payload(hrv_rmssd=40.0, resting_hr=60))
    _, high = _run(_payload(hrv_rmssd=90.0, resting_hr=40))
    # No history to compare against: both are an average day (it was 2 vs 86).
    assert low["recovery_score"] == high["recovery_score"]
    assert low["recovery_score"] > 50


# 3. Duration-only night keeps the reported time asleep -----------------------------------


def test_duration_only_night_keeps_reported_sleep_and_derives_in_bed():
    _, row = _run(_payload(source="intervals_icu", sleep_duration_min=420, sleep_awake_pct=6.7))
    assert row["sleep_duration_min"] == 420
    assert row["sleep_in_bed_min"] == 450  # 420 / (1 - 0.067)


# 4. A changed day's strain / debt carries into the following nights ----------------------


class _RowsDb:
    """Every biometrics select returns ``rows``; records updates / upserts."""

    def __init__(self, rows, workouts=None):
        self.rows = rows
        self.workouts = workouts or []
        self.updates: list = []
        self.upserts: list = []

    def table(self, name):
        db = self

        class Q:
            def __getattr__(self, _name):
                return lambda *a, **k: self

            def update(self, payload):
                db.updates.append((name, payload))
                return self

            def upsert(self, payload, **_k):
                db.upserts.append((name, payload))
                return self

            def execute(self):
                if name == "biometrics":
                    return SimpleNamespace(data=list(db.rows))
                if name == "workouts":
                    return SimpleNamespace(data=list(db.workouts))
                return SimpleNamespace(data=[])

        return Q()


def test_forward_propagation_reruns_stale_nights_and_stops_when_up_to_date():
    d0 = date(2026, 5, 1)
    rows = [
        {"date": "2026-05-01", "strain_score": 80, "sleep_debt_min": 60},  # changed day
        {"date": "2026-05-02", "strain_score": 0, "sleep_debt_min": 30, "sleep_need_min": 480},  # stale
        {"date": "2026-05-03", "strain_score": 0, "sleep_debt_min": 0, "sleep_need_min": 504},  # matches new D+1
        {"date": "2026-05-04", "strain_score": 0, "sleep_debt_min": 0, "sleep_need_min": 999},  # never reached
    ]
    reran = []

    def _fake_process(payload, athlete_id, db, **kw):
        assert kw["propagate_forward"] is False  # re-runs never propagate themselves
        reran.append(payload.date.isoformat())
        return {"sleep_need_min": 600, "sleep_debt_min": 30, "strain_score": 0}

    with patch.object(processing, "_process_and_save_biometrics", side_effect=_fake_process), patch(
        "app.core.body_cache.bump_body_cache_sync"
    ):
        n = processing._propagate_sleep_forward_sync(_RowsDb(rows), "a", d0, 0)
    # D+1 had need 480 but D's strain 80 / debt 60 imply 480 + 96 + 48 = 624: re-run.
    # D+2's stored 504 = 480 + 0.8 x 30 after the re-run: up to date, stop.
    assert reran == ["2026-05-02"]
    assert n == 1


def test_forward_propagation_does_nothing_for_today():
    today = datetime.now(timezone.utc).date()
    with patch.object(processing, "_process_and_save_biometrics") as proc:
        assert processing._propagate_sleep_forward_sync(_RowsDb([]), "a", today, 0) == 0
    proc.assert_not_called()


def test_late_workout_strain_change_propagates_forward():
    db = _RowsDb([{"date": "2026-05-20", "strain_score": 0}], workouts=[
        {"duration_seconds": 3600, "hr_zone_3_pct": 100, "started_at": "2026-05-20T08:00:00Z", "sport": "run"}
    ])
    with patch("app.services.heart_rate_series.load_series", return_value=None), patch.object(
        processing, "_propagate_sleep_forward_sync"
    ) as prop:
        strain = processing._refresh_daily_strain_for_day_sync(db, "a", date(2026, 5, 20), offset_min=0)
    assert strain > 0
    prop.assert_called_once()


def test_unchanged_strain_does_not_propagate():
    workouts = [{"duration_seconds": 3600, "hr_zone_3_pct": 100, "started_at": "2026-05-20T08:00:00Z", "sport": "run"}]
    strain = workouts_strain_parts(workouts)["strain"]
    db = _RowsDb([{"date": "2026-05-20", "strain_score": strain}], workouts=workouts)
    with patch("app.services.heart_rate_series.load_series", return_value=None), patch.object(
        processing, "_propagate_sleep_forward_sync"
    ) as prop:
        processing._refresh_daily_strain_for_day_sync(db, "a", date(2026, 5, 20), offset_min=0)
    prop.assert_not_called()


# 5. Implausible resting HR stays out of the baseline and the profile ---------------------


def test_plausible_rhr_filter():
    assert plausible_rhr_values([59, 81, 91, 82, 71, 78, 129, 94]) == [59, 81, 91, 82, 71, 78, 94]
    assert plausible_rhr_values([50, 52, 51, 90]) == [50, 52, 51]  # 90 is > 25 from the median
    assert rhr_is_plausible(94, [78.0])
    assert not rhr_is_plausible(129, [78.0])
    assert not rhr_is_plausible(25, [])


def test_implausible_resting_hr_does_not_set_the_profile():
    history = [
        {"date": "2026-05-17", "resting_hr": 60, "hrv_rmssd": None, "skin_temp": None},
        {"date": "2026-05-18", "resting_hr": 60, "hrv_rmssd": None, "skin_temp": None},
        {"date": "2026-05-19", "resting_hr": 60, "hrv_rmssd": None, "skin_temp": None},
    ]
    db, _ = _run(
        _payload(resting_hr=129),
        biometrics=[SimpleNamespace(data=None), SimpleNamespace(data=history), SimpleNamespace(data=None)],
    )
    profile = db.updates["athletes"][0]
    assert profile["resting_hr"] == 60  # it was round((60 * 3 + 129) / 4) = 77
    assert profile["rhr_baseline"] == 60


# 6. Deleting the last workout clears the PMC ---------------------------------------------


def test_no_workouts_clears_tss_history():
    db = MagicMock()
    db.table.return_value.select.return_value.eq.return_value.order.return_value.range.return_value.execute.return_value = SimpleNamespace(data=[])
    with patch("app.core.body_cache.bump_body_cache_sync"):
        processing.recalculate_tss_history("a", db)
    db.table.assert_any_call("tss_history")
    delete_eq = db.table.return_value.delete.return_value.eq
    delete_eq.assert_called_with("athlete_id", "a")
    delete_eq.return_value.execute.assert_called_once()
    delete_eq.return_value.lt.assert_not_called()


# 7. Strain is kept on a day without a biometrics row -------------------------------------


def test_strain_for_a_day_without_biometrics_row_is_upserted():
    db = _RowsDb([], workouts=[
        {"duration_seconds": 3600, "hr_zone_3_pct": 100, "started_at": "2026-05-20T08:00:00Z", "sport": "run"}
    ])
    with patch("app.services.heart_rate_series.load_series", return_value=None), patch.object(
        processing, "_propagate_sleep_forward_sync"
    ):
        strain = processing._refresh_daily_strain_for_day_sync(db, "a", date(2026, 5, 20), offset_min=0)
    assert strain > 0
    assert db.updates == []
    (table, sent), = db.upserts
    assert table == "biometrics"
    assert set(sent) == {"athlete_id", "date", "strain_score", "strain_load_cv", "strain_load_nm"}


def test_zero_strain_without_a_row_writes_nothing():
    db = _RowsDb([])
    with patch("app.services.heart_rate_series.load_series", return_value=None):
        processing._refresh_daily_strain_for_day_sync(db, "a", date(2026, 5, 20), offset_min=0)
    assert db.upserts == [] and db.updates == []


# 8. Readiness form uses the CTL of the day before ----------------------------------------


def test_readiness_uses_prior_day_ctl():
    _, row = _run(
        _payload(),
        tss_history=[
            SimpleNamespace(data={"ctl": 60.0}),  # today's CTL, with today's training
            SimpleNamespace(data=[{"date": "2026-05-18", "atl": 30.0, "ctl": 40.0}, {"date": "2026-05-19", "atl": 35.0, "ctl": 45.0}]),
        ],
    )
    assert row["readiness_score"] == compute_readiness_score(45.0 - 35.0, None)
    assert row["readiness_score"] != compute_readiness_score(60.0 - 35.0, None)


# 9. The body cache is retired after the PMC is written -----------------------------------


def test_pmc_cache_bump_comes_after_the_upsert():
    order: list[str] = []
    db = MagicMock()
    db.table.return_value.select.return_value.eq.return_value.order.return_value.range.return_value.execute.return_value = SimpleNamespace(
        data=[{"started_at": "2026-05-20T10:00:00Z", "tss": 50.0, "sport": "run", "source": "garmin", "duration_seconds": 3600}]
    )
    db.table.return_value.select.return_value.eq.return_value.single.return_value.execute.return_value = SimpleNamespace(
        data={"timezone_offset_min": 0}
    )
    db.table.return_value.upsert.return_value.execute.side_effect = lambda: order.append("upsert")
    with patch("app.core.body_cache.bump_body_cache_sync", side_effect=lambda *_a: order.append("bump")):
        processing.recalculate_tss_history("a", db)
    assert order == ["upsert", "bump"]


# 10. The same session from two sources counts once ---------------------------------------


def _w(source, start, dur, sport="run", **kw):
    return {"source": source, "sport": sport, "started_at": start, "duration_seconds": dur, **kw}


def test_cross_source_duplicate_is_dropped_keeping_higher_priority():
    rows = [
        _w("strava", "2026-05-20T10:00:30Z", 3500, tss=60),
        _w("garmin", "2026-05-20T10:00:00Z", 3600, tss=62),
    ]
    assert drop_cross_source_duplicates(rows) == [rows[1]]


def test_non_duplicates_are_kept():
    base = _w("garmin", "2026-05-20T10:00:00Z", 3600)
    assert len(drop_cross_source_duplicates([base, _w("garmin", "2026-05-20T10:01:00Z", 3600)])) == 2  # same source
    assert len(drop_cross_source_duplicates([base, _w("strava", "2026-05-20T10:01:00Z", 3600, sport="ride")])) == 2
    assert len(drop_cross_source_duplicates([base, _w("strava", "2026-05-20T10:05:00Z", 3600)])) == 2  # 5 min apart
    assert len(drop_cross_source_duplicates([base, _w("strava", "2026-05-20T10:00:00Z", 1800)])) == 2  # half as long


def test_day_strain_counts_a_duplicated_session_once():
    one = _w("garmin", "2026-05-20T10:00:00Z", 3600, hr_zone_3_pct=100)
    two = _w("strava", "2026-05-20T10:01:00Z", 3600, hr_zone_3_pct=100)
    assert workouts_strain_parts([one, two]) == workouts_strain_parts([one])


def test_pmc_counts_a_duplicated_session_once():
    db = MagicMock()
    db.table.return_value.select.return_value.eq.return_value.order.return_value.range.return_value.execute.return_value = SimpleNamespace(
        data=[
            _w("garmin", "2026-05-20T10:00:00Z", 3600, tss=60.0),
            _w("strava", "2026-05-20T10:00:40Z", 3580, tss=55.0),
        ]
    )
    db.table.return_value.select.return_value.eq.return_value.single.return_value.execute.return_value = SimpleNamespace(
        data={"timezone_offset_min": 0}
    )
    with patch("app.core.body_cache.bump_body_cache_sync"):
        processing.recalculate_tss_history("a", db)
    records = db.table.return_value.upsert.call_args.args[0]
    assert records[0]["date"] == "2026-05-20" and records[0]["daily_tss"] == 60.0
