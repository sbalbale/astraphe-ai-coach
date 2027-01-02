from __future__ import annotations

from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.models.biometrics import DailyBiometrics
from app.services import processing


class _BioQuery:
    def __init__(self, db: "_BioDb", table_name: str, response):
        self.db = db
        self.table_name = table_name
        self._response = response if response is not None else SimpleNamespace(data=None)

    def select(self, *_a, **_k):
        return self

    def eq(self, *_a, **_k):
        return self

    def gte(self, *_a, **_k):
        return self

    def lt(self, *_a, **_k):
        return self

    def lte(self, *_a, **_k):
        return self

    def limit(self, *_a, **_k):
        return self

    def order(self, *_a, **_k):
        return self

    def single(self):
        return self

    def maybe_single(self):
        return self

    def update(self, payload):
        self.db.updates.setdefault(self.table_name, []).append(payload)
        return self

    def upsert(self, payload, **_k):
        self.db.upserts.setdefault(self.table_name, []).append(payload)
        return self

    def execute(self):
        if isinstance(self._response, Exception):
            raise self._response
        return self._response


class _BioDb:
    """
    Queue-based fake: each call to db.table(name) pops the next queued response
    for that table name, matching the exact call order process_and_save_biometrics
    issues its queries in. Recorded updates/upserts are inspectable afterward.
    """

    def __init__(self, responses: dict[str, list]):
        self._queues = {k: list(v) for k, v in responses.items()}
        self.updates: dict[str, list] = {}
        self.upserts: dict[str, list] = {}

    def table(self, name):
        queue = self._queues.get(name, [])
        response = queue.pop(0) if queue else SimpleNamespace(data=None)
        return _BioQuery(self, name, response)


def _default_responses(**overrides) -> dict[str, list]:
    responses = {
        "sleep_periods": [SimpleNamespace(data=[])],
        "biometrics": [
            SimpleNamespace(data=None),  # prev day
            SimpleNamespace(data=[]),  # 42d history
            SimpleNamespace(data=None),  # existing today row
        ],
        "athletes": [
            SimpleNamespace(data={"max_hr": 190, "threshold_hr": 165}),  # fetched in parallel block
        ],
        "tss_history": [
            SimpleNamespace(data={"ctl": 40.0}),  # current ctl
            SimpleNamespace(data=[{"atl": 30.0}, {"atl": 35.0}]),  # 30d atl history
        ],
        "workouts": [SimpleNamespace(data=[])],
    }
    responses.update(overrides)
    return responses


def _payload(**overrides) -> DailyBiometrics:
    base = dict(date=date(2026, 5, 20), source="whoop")
    base.update(overrides)
    return DailyBiometrics(**base)


def test_process_and_save_biometrics_minimal_payload_upserts_row():
    db = _BioDb(_default_responses())
    processing.process_and_save_biometrics(_payload(), "athlete-1", db, skip_pmc_recalc=True)

    assert "biometrics" in db.upserts
    payload = db.upserts["biometrics"][0]
    assert payload["athlete_id"] == "athlete-1"
    assert payload["date"] == "2026-05-20"
    assert "athletes" in db.updates  # profile baseline update always happens


def test_process_and_save_biometrics_with_sleep_session_upserts_sleep_period():
    # sleep_periods is queried twice in this flow: once for the session upsert
    # (return value unused) and once for the aggregation select -- the queue
    # needs an entry for each call, in order.
    period_row = {
        "in_bed_min": 480,
        "duration_min": 420,
        "awake_pct": 12.5,
        "deep_pct": 20.0,
        "rem_pct": 25.0,
        "light_pct": 42.5,
        "started_at": "2026-05-19T22:00:00Z",
        "ended_at": "2026-05-20T06:00:00Z",
    }
    db = _BioDb(
        _default_responses(
            sleep_periods=[
                SimpleNamespace(data=None),  # upsert() return value, unused
                SimpleNamespace(data=[period_row]),  # aggregation select
            ]
        )
    )
    payload = _payload(
        sleep_bedtime=datetime(2026, 5, 19, 22, 0, tzinfo=timezone.utc),
        sleep_wakeup=datetime(2026, 5, 20, 6, 0, tzinfo=timezone.utc),
        sleep_score=85,
        sleep_deep_pct=20.0,
        sleep_rem_pct=25.0,
        sleep_light_pct=42.5,
        sleep_awake_pct=12.5,
    )
    processing.process_and_save_biometrics(payload, "athlete-1", db, skip_pmc_recalc=True)

    assert "sleep_periods" in db.upserts
    session = db.upserts["sleep_periods"][0]
    assert session["in_bed_min"] > 0
    bio_payload = db.upserts["biometrics"][0]
    assert bio_payload["sleep_score"] is not None
    # The aggregation loop actually ran over the queried period row.
    assert bio_payload["sleep_deep_pct"] == 20.0
    assert bio_payload["sleep_duration_min"] > 0


def test_process_and_save_biometrics_duration_only_backup_path():
    """No sleep_periods rows and no bedtime/wakeup -> uses payload.sleep_duration_min fallback."""
    db = _BioDb(_default_responses())
    payload = _payload(sleep_duration_min=420, sleep_awake_pct=10.0)
    processing.process_and_save_biometrics(payload, "athlete-1", db, skip_pmc_recalc=True)

    bio_payload = db.upserts["biometrics"][0]
    assert bio_payload["sleep_duration_min"] is not None


def test_process_and_save_biometrics_computes_recovery_score_when_hrv_and_rhr_present():
    db = _BioDb(_default_responses())
    payload = _payload(hrv_rmssd=55.0, resting_hr=48)
    processing.process_and_save_biometrics(payload, "athlete-1", db, skip_pmc_recalc=True)

    bio_payload = db.upserts["biometrics"][0]
    assert bio_payload["recovery_score"] is not None
    assert bio_payload["hrv_rmssd"] == 55.0


def test_process_and_save_biometrics_falls_back_to_existing_recovery_score_without_hrv():
    db = _BioDb(
        _default_responses(
            biometrics=[
                SimpleNamespace(data=None),
                SimpleNamespace(data=[]),
                SimpleNamespace(data={"recovery_score": 72}),  # existing row has a recovery score
            ]
        )
    )
    payload = _payload()  # no hrv_rmssd / resting_hr
    processing.process_and_save_biometrics(payload, "athlete-1", db, skip_pmc_recalc=True)

    bio_payload = db.upserts["biometrics"][0]
    assert bio_payload["recovery_score"] == 72


def test_process_and_save_biometrics_estimates_threshold_hr_when_missing(monkeypatch):
    db = _BioDb(
        _default_responses(
            athletes=[SimpleNamespace(data={"max_hr": 190, "threshold_hr": None})],
        )
    )
    from app.services import anchor_history

    scheduled: list = []
    monkeypatch.setattr(anchor_history, "schedule_hr_rescore", lambda db_, aid: scheduled.append(aid))
    processing.process_and_save_biometrics(_payload(resting_hr=48), "athlete-1", db, skip_pmc_recalc=True)

    profile_update = db.updates["athletes"][0]
    assert profile_update.get("threshold_hr_source") == "estimated"
    # The new threshold scores heart-rate-only workouts: they're re-scored in the background.
    assert scheduled == ["athlete-1"]


def test_process_and_save_biometrics_normalizes_absolute_skin_temp_to_deviation():
    """WHOOP-style absolute skin_temp gets converted to a delta from the athlete's
    own 7-day trailing average (excluding today), same math as the mobile
    recovery page's baselineAvg7d/signedDeltaVsBaseline."""
    db = _BioDb(
        _default_responses(
            biometrics=[
                SimpleNamespace(data=None),  # prev day
                SimpleNamespace(
                    data=[
                        {"date": f"2026-05-{day:02d}", "resting_hr": None, "hrv_rmssd": None, "skin_temp": 33.0}
                        for day in range(13, 20)  # the 7 days before the 2026-05-20 payload
                    ]
                ),
                SimpleNamespace(data=None),  # existing today row
            ]
        )
    )
    payload = _payload(skin_temp=34.0)  # +1.0C above the 33.0 baseline average
    processing.process_and_save_biometrics(payload, "athlete-1", db, skip_pmc_recalc=True)

    bio_payload = db.upserts["biometrics"][0]
    assert bio_payload["skin_temp"] == 34.0
    assert bio_payload["skin_temp_deviation_c"] == 1.0


def _skin_temp_history_db(rows: list[dict]) -> _BioDb:
    return _BioDb(
        _default_responses(
            biometrics=[
                SimpleNamespace(data=None),  # prev day
                SimpleNamespace(data=rows),  # 42d history
                SimpleNamespace(data=None),  # existing today row
            ]
        )
    )


def _hist(day: int, temp, month: int = 5) -> dict:
    return {"date": f"2026-{month:02d}-{day:02d}", "resting_hr": None, "hrv_rmssd": None, "skin_temp": temp}


def test_skin_temp_baseline_excludes_todays_own_stored_value():
    """A re-sync of today must not fold today's already-stored skin_temp into its own
    baseline (that would shrink the deviation toward 0)."""
    rows = [_hist(d, 33.0) for d in range(13, 20)] + [_hist(20, 35.0)]  # 20th == payload date
    db = _skin_temp_history_db(rows)
    processing.process_and_save_biometrics(_payload(skin_temp=34.0), "athlete-1", db, skip_pmc_recalc=True)

    assert db.upserts["biometrics"][0]["skin_temp_deviation_c"] == 1.0  # not diluted by the 35.0


def test_skin_temp_baseline_uses_only_the_prior_7_calendar_days():
    """Older readings (a gap in data) don't stretch the window past 7 days."""
    rows = [_hist(1, 40.0), _hist(5, 40.0)] + [_hist(d, 33.0) for d in (15, 17, 19)]
    db = _skin_temp_history_db(rows)
    processing.process_and_save_biometrics(_payload(skin_temp=34.0), "athlete-1", db, skip_pmc_recalc=True)

    assert db.upserts["biometrics"][0]["skin_temp_deviation_c"] == 1.0


def test_skin_temp_baseline_ignores_zero_readings():
    rows = [_hist(d, 33.0) for d in (16, 17, 18)] + [_hist(19, 0.0)]
    db = _skin_temp_history_db(rows)
    processing.process_and_save_biometrics(_payload(skin_temp=34.0), "athlete-1", db, skip_pmc_recalc=True)

    assert db.upserts["biometrics"][0]["skin_temp_deviation_c"] == 1.0


def test_skin_temp_no_deviation_when_only_out_of_window_history():
    db = _skin_temp_history_db([_hist(1, 33.0), _hist(20, 35.0)])
    processing.process_and_save_biometrics(_payload(skin_temp=34.0), "athlete-1", db, skip_pmc_recalc=True)

    assert db.upserts["biometrics"][0].get("skin_temp_deviation_c") is None


def test_process_and_save_biometrics_garmin_native_deviation_skips_normalization():
    """Garmin already supplies a deviation directly -- it should pass through
    unchanged, not get recomputed against skin_temp history (which is empty
    for a Garmin-only payload since Garmin never sets skin_temp)."""
    db = _BioDb(_default_responses())
    payload = _payload(source="garmin", skin_temp_deviation_c=0.3)
    processing.process_and_save_biometrics(payload, "athlete-1", db, skip_pmc_recalc=True)

    bio_payload = db.upserts["biometrics"][0]
    assert bio_payload["skin_temp_deviation_c"] == 0.3


def test_process_and_save_biometrics_no_deviation_without_baseline_history():
    """Absolute skin_temp with no prior history yields no deviation yet, rather
    than a misleading delta-from-nothing."""
    db = _BioDb(_default_responses())  # empty 42d history
    payload = _payload(skin_temp=34.0)
    processing.process_and_save_biometrics(payload, "athlete-1", db, skip_pmc_recalc=True)

    bio_payload = db.upserts["biometrics"][0]
    assert bio_payload["skin_temp"] == 34.0
    assert bio_payload.get("skin_temp_deviation_c") is None


def test_process_and_save_biometrics_uses_history_baselines_when_present():
    db = _BioDb(
        _default_responses(
            biometrics=[
                SimpleNamespace(data={"sleep_debt_min": 30.0, "strain_score": 40}),  # prev day
                SimpleNamespace(
                    data=[{"resting_hr": 50, "hrv_rmssd": 60.0}, {"resting_hr": 48, "hrv_rmssd": 62.0}]
                ),
                SimpleNamespace(data=None),
            ]
        )
    )
    processing.process_and_save_biometrics(
        _payload(hrv_rmssd=58.0, resting_hr=49), "athlete-1", db, skip_pmc_recalc=True
    )

    assert "biometrics" in db.upserts  # completes without error using history-derived baselines


def test_process_and_save_biometrics_triggers_pmc_recalc_when_not_skipped():
    db = _BioDb(_default_responses())
    with patch.object(processing, "recalculate_tss_history", MagicMock()) as mock_recalc:
        processing.process_and_save_biometrics(_payload(), "athlete-1", db, skip_pmc_recalc=False)

    mock_recalc.assert_called_once_with("athlete-1", db)


# ---------------------------------------------------------------------------
# Audit D-H1 / D-H2: one sleep source per night; no invented 0-minute nights
# ---------------------------------------------------------------------------


def test_periods_from_best_source_keeps_one_source():
    garmin = {"source": "garmin", "in_bed_min": 440}
    garmin_nap = {"source": "garmin", "in_bed_min": 30, "is_nap": True}
    whoop = {"source": "whoop", "in_bed_min": 450}
    kept = processing._periods_from_best_source([whoop, garmin, garmin_nap])
    assert kept == [garmin, garmin_nap]  # garmin outranks whoop for sleep; its nap stays
    assert processing._periods_from_best_source([whoop]) == [whoop]
    assert processing._periods_from_best_source([]) == []


def test_payload_without_sleep_does_not_write_a_zero_night():
    db = _BioDb(
        _default_responses(
            biometrics=[
                SimpleNamespace(data=None),
                SimpleNamespace(data=[]),
                SimpleNamespace(data={"sleep_duration_min": 420, "sleep_score": 81, "sleep_debt_min": 30,
                                      "metric_sources": {"sleep_duration_min": "intervals_icu"}}),
            ]
        )
    )
    processing.process_and_save_biometrics(_payload(weight_kg=80.0), "athlete-1", db, skip_pmc_recalc=True)
    row = db.upserts["biometrics"][0]
    assert row["sleep_duration_min"] == 420  # the real night survives
    # scored from the stored 420-minute night, not from an invented 0
    assert row["sleep_score"] is not None and row["sleep_score"] > 50


def test_recovery_without_sleep_is_not_dragged_down():
    from app.services.algorithms import compute_recovery_score

    args = dict(hrv_today=60, hrv_avg_30d=60, hrv_std_30d=5, rhr_today=50, rhr_avg_30d=50, rhr_std_30d=2,
                prior_day_atl=30, prior_day_atl_max_30d=60)
    no_sleep = compute_recovery_score(sleep_score=None, **args)
    zero_sleep = compute_recovery_score(sleep_score=0, **args)
    assert no_sleep > zero_sleep


def test_write_body_metrics_never_overrides_a_manual_weight():
    from unittest.mock import MagicMock

    db = MagicMock()
    db.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value = (
        SimpleNamespace(data=[{"weight_kg": 83.91, "metric_sources": {"weight_kg": "manual"}}])
    )
    assert processing.write_body_metrics(db, "a", date(2026, 11, 2), "whoop", weight_kg=85.05) == []
    db.table.return_value.upsert.assert_not_called()

    db.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value = (
        SimpleNamespace(data=[{"weight_kg": 85.0, "metric_sources": {"weight_kg": "intervals_icu"}}])
    )
    assert processing.write_body_metrics(db, "a", date(2026, 11, 2), "whoop", weight_kg=85.05) == ["weight_kg"]
    sent = db.table.return_value.upsert.call_args.args[0]
    assert sent["weight_kg"] == 85.05 and sent["metric_sources"]["weight_kg"] == "whoop"


def test_baselines_use_only_prior_days_plus_todays_payload_once():
    from unittest.mock import patch as _patch

    history = [
        {"date": "2026-05-16", "resting_hr": 52, "hrv_rmssd": 58.0, "skin_temp": None},
        {"date": "2026-05-17", "resting_hr": 49, "hrv_rmssd": 59.0, "skin_temp": None},
        {"date": "2026-05-18", "resting_hr": 50, "hrv_rmssd": 60.0, "skin_temp": None},
        {"date": "2026-05-19", "resting_hr": 51, "hrv_rmssd": 61.0, "skin_temp": None},
        {"date": "2026-05-20", "resting_hr": 70, "hrv_rmssd": 20.0, "skin_temp": None},  # stored copy of "today"
        {"date": "2026-05-25", "resting_hr": 80, "hrv_rmssd": 10.0, "skin_temp": None},  # a later day
    ]
    db = _BioDb(_default_responses(biometrics=[
        SimpleNamespace(data=None), SimpleNamespace(data=history), SimpleNamespace(data=None),
    ]))
    seen = []
    real = processing.compute_ewma_stats

    def _capture(arr, span):
        seen.append(list(arr))
        return real(arr, span)

    with _patch.object(processing, "compute_ewma_stats", side_effect=_capture):
        processing.process_and_save_biometrics(_payload(hrv_rmssd=55.0, resting_hr=48), "athlete-1", db, skip_pmc_recalc=True)
    assert [52.0, 49.0, 50.0, 51.0, 48.0] in seen   # RHR: prior days + today's payload once
    assert [58.0, 59.0, 60.0, 61.0, 55.0] in seen   # HRV likewise


def test_periods_from_best_source_keeps_other_sources_main_sleep():
    """A nap-only top source must not drop another source's full night (review F6)."""
    garmin_nap = {"source": "garmin", "in_bed_min": 30, "is_nap": True}
    whoop = {"source": "whoop", "in_bed_min": 480, "is_nap": False}
    kept = processing._periods_from_best_source([whoop, garmin_nap])
    assert whoop in kept and garmin_nap in kept


def test_periods_from_best_source_naps_from_one_source():
    garmin_nap = {"source": "garmin", "in_bed_min": 30, "is_nap": True}
    whoop_nap = {"source": "whoop", "in_bed_min": 32, "is_nap": True}
    whoop = {"source": "whoop", "in_bed_min": 480}
    kept = processing._periods_from_best_source([whoop, garmin_nap, whoop_nap])
    assert kept == [whoop, garmin_nap]  # one main sleep, naps from the top-ranked nap source


def test_sleep_period_upsert_failure_doesnt_sink_the_day():
    """A failed sleep_periods write (e.g. a unique-key clash) must not lose HRV/RHR (review F1)."""
    db = _BioDb(
        _default_responses(
            sleep_periods=[
                RuntimeError("duplicate key value violates unique constraint"),  # upsert
                SimpleNamespace(data=[]),  # aggregation select
            ]
        )
    )
    payload = _payload(
        sleep_bedtime=datetime(2026, 5, 19, 22, 0, tzinfo=timezone.utc),
        sleep_wakeup=datetime(2026, 5, 20, 6, 0, tzinfo=timezone.utc),
        hrv_rmssd=62.0,
    )
    processing.process_and_save_biometrics(payload, "athlete-1", db, skip_pmc_recalc=True)
    bio_payload = db.upserts["biometrics"][0]
    assert bio_payload["hrv_rmssd"] == 62.0


# ---------------------------------------------------------------------------
# Naps: kept out of the night (time asleep, in bed, score), but pay down debt
# ---------------------------------------------------------------------------

_MAIN_NIGHT = {
    "source": "whoop", "in_bed_min": 420, "awake_pct": 0.0, "deep_pct": 20.0, "rem_pct": 25.0,
    "light_pct": 55.0, "started_at": "2026-05-19T23:00:00Z", "ended_at": "2026-05-20T06:00:00Z",
}
_NAP = {
    "source": "whoop", "in_bed_min": 40, "awake_pct": 0.0, "is_nap": True,
    "started_at": "2026-05-20T14:00:00Z", "ended_at": "2026-05-20T14:40:00Z",
}


def _night_row(periods):
    db = _BioDb(_default_responses(sleep_periods=[SimpleNamespace(data=periods)]))
    processing.process_and_save_biometrics(_payload(), "athlete-1", db, skip_pmc_recalc=True)
    return db.upserts["biometrics"][0]


def test_nap_stays_out_of_the_night_but_pays_down_debt():
    without = _night_row([_MAIN_NIGHT])
    with_nap = _night_row([_MAIN_NIGHT, _NAP])
    assert with_nap["sleep_duration_min"] == 420
    assert with_nap["sleep_in_bed_min"] == 420
    assert with_nap["sleep_score"] == without["sleep_score"]
    assert with_nap["sleep_bedtime"] == _MAIN_NIGHT["started_at"]
    # need 480 (8 h, no strain or carried debt): 60 min short, 40 of it napped back
    assert without["sleep_debt_min"] == 60
    assert with_nap["sleep_debt_min"] == 20


def test_nap_payload_alone_is_not_taken_as_the_night():
    db = _BioDb(_default_responses(sleep_periods=[SimpleNamespace(data=None), SimpleNamespace(data=[_NAP])]))
    payload = _payload(
        is_nap=True, sleep_duration_min=40,
        sleep_bedtime=datetime(2026, 5, 20, 14, 0, tzinfo=timezone.utc),
        sleep_wakeup=datetime(2026, 5, 20, 14, 40, tzinfo=timezone.utc),
    )
    processing.process_and_save_biometrics(payload, "athlete-1", db, skip_pmc_recalc=True)
    row = db.upserts["biometrics"][0]
    assert row.get("sleep_duration_min") is None
    assert row.get("sleep_score") is None


def test_reprocess_replaces_a_stored_nap_inflated_night_from_a_better_source():
    """A reprocess passes the HRV source; the night from sleep_periods must still replace
    the stored (nap-inflated) total that came from the periods' own, higher-ranked source."""
    main = {**_MAIN_NIGHT, "source": "garmin"}
    nap = {**_NAP, "source": "garmin"}
    stored = {"sleep_duration_min": 460, "sleep_in_bed_min": 460, "hrv_source": "intervals_icu",
              "metric_sources": {"sleep_duration_min": "garmin", "sleep_in_bed_min": "garmin"}}
    db = _BioDb(_default_responses(
        sleep_periods=[SimpleNamespace(data=[main, nap])],
        biometrics=[SimpleNamespace(data=None), SimpleNamespace(data=[]), SimpleNamespace(data=stored)],
    ))
    processing.process_and_save_biometrics(_payload(source="intervals_icu"), "athlete-1", db, skip_pmc_recalc=True)
    row = db.upserts["biometrics"][0]
    assert row["sleep_duration_min"] == 420
    assert row["sleep_in_bed_min"] == 420
    assert row["metric_sources"]["sleep_duration_min"] == "garmin"


def test_nap_comes_off_after_the_debt_cap():
    """A 3h 20m shortfall caps at 2h 30m, then the 1h 37m nap comes off in full: 53m left.
    (The nap used to come off before the cap, so most of it was lost in the part above it.)"""
    short_night = {**_MAIN_NIGHT, "in_bed_min": 280}
    long_nap = {**_NAP, "in_bed_min": 97}
    row = _night_row([short_night, long_nap])
    assert row["sleep_debt_min"] == 150 - 97


def test_carried_debt_can_reach_two_hours():
    from app.services.algorithms import MAX_DEBT_LEFT_MIN, SLEEP_DEBT_DECAY_RATE, compute_sleep_need

    assert compute_sleep_need(480, 0, MAX_DEBT_LEFT_MIN * SLEEP_DEBT_DECAY_RATE) == 480 + 120


# ---- profile resting HR follows the measured baseline -------------------------------


def _rhr_history(*days_and_values):
    return [{"date": d, "resting_hr": v, "hrv_rmssd": None, "skin_temp": None} for d, v in days_and_values]


def _run_rhr(history, athlete, payload_date=date(2026, 5, 20), rhr=48):
    db = _BioDb(_default_responses(
        biometrics=[SimpleNamespace(data=None), SimpleNamespace(data=history), SimpleNamespace(data=None)],
        athletes=[SimpleNamespace(data=athlete)],
    ))
    processing.process_and_save_biometrics(_payload(date=payload_date, resting_hr=rhr), "athlete-1", db, skip_pmc_recalc=True)
    return db.updates["athletes"][0]


def test_measured_resting_hr_follows_the_baseline():
    upd = _run_rhr(_rhr_history(("2026-05-18", 50), ("2026-05-19", 52)), {"max_hr": 190, "threshold_hr": 165, "resting_hr_source": "measured"})
    assert upd["resting_hr"] == 50 and upd["resting_hr_source"] == "measured"


def test_manual_resting_hr_is_never_replaced():
    upd = _run_rhr(_rhr_history(("2026-05-18", 50), ("2026-05-19", 52)), {"max_hr": 190, "threshold_hr": 165, "resting_hr_source": "manual"})
    assert "resting_hr" not in upd


def test_no_readings_no_resting_hr_write():
    # baseline_rhr defaults to 50 without readings; that used to land on the profile
    upd = _run_rhr([], {"max_hr": 190, "threshold_hr": 165}, rhr=None)
    assert "resting_hr" not in upd


def test_reprocessing_an_old_day_leaves_resting_hr_alone():
    hist = _rhr_history(("2026-05-18", 50), ("2026-05-19", 52), ("2026-05-25", 60))
    upd = _run_rhr(hist, {"max_hr": 190, "threshold_hr": 165, "resting_hr_source": "measured"})
    assert "resting_hr" not in upd
