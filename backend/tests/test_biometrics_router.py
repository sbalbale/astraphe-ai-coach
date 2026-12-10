from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.dependencies import get_current_athlete, get_user_db
from app.main import app
from app.routers import biometrics as biometrics_router
from app.routers.biometrics import _attach_running_zscores


def test_attach_running_zscores_noop_on_empty_rows():
    rows: list[dict] = []
    _attach_running_zscores(rows, "hrv_rmssd", "hrv_z")
    assert rows == []


def test_attach_running_zscores_first_value_is_zero():
    rows = [{"hrv_rmssd": 50.0}]
    _attach_running_zscores(rows, "hrv_rmssd", "hrv_z")
    assert rows[0]["hrv_z"] == 0.0


def test_attach_running_zscores_none_for_missing_or_zero_values():
    rows = [{"hrv_rmssd": None}, {"hrv_rmssd": 0}]
    _attach_running_zscores(rows, "hrv_rmssd", "hrv_z")
    assert rows[0]["hrv_z"] is None
    assert rows[1]["hrv_z"] is None


def test_attach_running_zscores_computes_deviation_after_baseline():
    rows = [{"hrv_rmssd": v} for v in [50.0, 55.0, 80.0]]
    _attach_running_zscores(rows, "hrv_rmssd", "hrv_z")

    assert rows[0]["hrv_z"] == 0.0
    assert rows[1]["hrv_z"] is None  # not enough history yet (seen < 2)
    assert rows[2]["hrv_z"] is not None
    assert rows[2]["hrv_z"] > 0  # 80 is well above the running baseline


def test_attach_running_zscores_handles_non_numeric_gracefully():
    rows = [{"hrv_rmssd": "not-a-number"}]
    _attach_running_zscores(rows, "hrv_rmssd", "hrv_z")
    assert rows[0]["hrv_z"] is None


class _BiometricsQuery:
    def __init__(self, rows):
        self._rows = rows

    def select(self, *_a, **_k):
        return self

    def eq(self, *_a, **_k):
        return self

    def gte(self, *_a, **_k):
        return self

    def lte(self, *_a, **_k):
        return self

    def lt(self, column, value):
        return _BiometricsQuery([r for r in self._rows if str(r.get(column, "")) < str(value)])

    def order(self, *_a, **_k):
        return self

    def limit(self, *_a, **_k):
        return self

    def range(self, start, end):
        # Like PostgREST: one page of an ordered result, at most 1000 rows.
        q = _BiometricsQuery(self._rows[start : min(end + 1, start + 1000)])
        return q

    def execute(self):
        return SimpleNamespace(data=self._rows)


class _BiometricsDb:
    def __init__(self, bio_rows, period_rows=None, segment_rows=None):
        self._bio_rows = bio_rows
        self._period_rows = period_rows or []
        self._segment_rows = segment_rows or []

    def table(self, name):
        if name == "biometrics":
            return _BiometricsQuery(self._bio_rows)
        if name == "sleep_periods":
            return _BiometricsQuery(self._period_rows)
        if name == "sleep_stage_segments":
            return _BiometricsQuery(self._segment_rows)
        raise AssertionError(f"unexpected table {name}")


def _override(db):
    app.dependency_overrides[get_current_athlete] = lambda: "athlete-1"
    app.dependency_overrides[get_user_db] = lambda: db


def test_get_biometrics_returns_series_with_pagination_defaults():
    rows = [
        {"date": "2026-05-20", "hrv_rmssd": 55, "resting_hr": 48, "sleep_duration_min": 420, "sleep_score": 80},
    ]
    _override(_BiometricsDb(rows))
    try:
        with TestClient(app) as client:
            res = client.get("/v1/biometrics")
    finally:
        app.dependency_overrides = {}

    assert res.status_code == 200
    body = res.json()
    assert body["hrvData"] == [55]
    assert body["sleepData"] == [7.0]
    assert body["sleepScores"] == [80]
    assert body["series"][0]["periods"] == []
    assert body["page"]["limit"] == 60


def test_get_biometrics_respects_explicit_date_range():
    rows = [{"date": "2026-05-20"}]
    _override(_BiometricsDb(rows))
    try:
        with TestClient(app) as client:
            res = client.get(
                "/v1/biometrics",
                params={"start_date": "2026-05-01", "end_date": "2026-05-31"},
            )
    finally:
        app.dependency_overrides = {}

    assert res.status_code == 200
    body = res.json()
    assert body["page"]["start_date"] == "2026-05-01"
    assert body["page"]["end_date"] == "2026-05-31"
    assert body["page"]["has_more"] is False


def test_get_biometrics_all_flag_returns_unbounded_series():
    rows = [{"date": "2026-05-20"}]
    _override(_BiometricsDb(rows))
    try:
        with TestClient(app) as client:
            res = client.get("/v1/biometrics", params={"all": True})
    finally:
        app.dependency_overrides = {}

    assert res.status_code == 200
    body = res.json()
    assert body["page"]["start_date"] is None
    assert body["page"]["end_date"] is None


def test_get_biometrics_attaches_periods_by_date():
    rows = [{"date": "2026-05-20"}]
    periods = [{"date": "2026-05-20", "started_at": "2026-05-20T22:00:00Z"}]
    _override(_BiometricsDb(rows, period_rows=periods))
    try:
        with TestClient(app) as client:
            res = client.get("/v1/biometrics")
    finally:
        app.dependency_overrides = {}

    assert res.status_code == 200
    assert res.json()["series"][0]["periods"] == periods


def test_get_biometrics_attaches_stage_segments_by_date_in_iso_utc():
    rows = [{"date": "2026-05-20"}, {"date": "2026-05-21"}]
    segments = [
        # PostgREST returns timestamptz as '+00:00'; API normalises to 'Z'
        {"date": "2026-05-20", "stage": "light", "start_at": "2026-05-20T03:09:18+00:00", "end_at": "2026-05-20T03:24:18+00:00"},
        {"date": "2026-05-20", "stage": "deep", "start_at": "2026-05-20T03:24:18+00:00", "end_at": "2026-05-20T04:01:18+00:00"},
    ]
    _override(_BiometricsDb(rows, segment_rows=segments))
    try:
        with TestClient(app) as client:
            res = client.get("/v1/biometrics")
    finally:
        app.dependency_overrides = {}

    assert res.status_code == 200
    by_date = {r["date"]: r for r in res.json()["series"]}
    assert by_date["2026-05-20"]["stage_segments"] == [
        {"stage": "light", "start_at": "2026-05-20T03:09:18Z", "end_at": "2026-05-20T03:24:18Z"},
        {"stage": "deep", "start_at": "2026-05-20T03:24:18Z", "end_at": "2026-05-20T04:01:18Z"},
    ]
    assert by_date["2026-05-21"]["stage_segments"] == []  # night with no segments


def test_get_biometrics_stage_segments_empty_when_none_stored():
    _override(_BiometricsDb([{"date": "2026-05-20"}]))
    try:
        with TestClient(app) as client:
            res = client.get("/v1/biometrics")
    finally:
        app.dependency_overrides = {}

    assert res.status_code == 200
    assert res.json()["series"][0]["stage_segments"] == []


def test_ingest_daily_biometrics_saves_before_responding():
    _override(_BiometricsDb([]))
    with patch.object(biometrics_router, "process_and_save_biometrics") as mock_process:
        try:
            with TestClient(app) as client:
                res = client.post(
                    "/v1/biometrics/daily",
                    json={
                        "date": "2026-05-20",
                        "source": "manual",
                        "resting_hr": 48,
                        "hrv_rmssd": 55,
                    },
                )
        finally:
            app.dependency_overrides = {}

    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "success"
    assert body["date"] == "2026-05-20"
    mock_process.assert_called_once()
    args = mock_process.call_args[0]
    assert args[0].date.isoformat() == "2026-05-20"
    assert args[1] == "athlete-1"


def test_newest_nights_keep_their_sleep_stage_timeline_past_1000_segments():
    """Production: 1065 segments in a 60-day page; one request returned the oldest 1000, so the
    newest nights (Nov 2-4) lost their hypnogram after a Garmin sleep backfill."""
    segs = [
        {"date": f"2026-10-{d:02d}", "stage": "light", "start_at": f"2026-10-{d:02d}T{h:02d}:00:00+00:00", "end_at": f"2026-10-{d:02d}T{h:02d}:30:00+00:00"}
        for d in range(1, 32)
        for h in range(0, 24)
        for _ in range(2)
    ]  # 31 nights x 48 = 1488 segments
    rows = [{"date": "2026-10-31"}, {"date": "2026-10-01"}]
    _override(_BiometricsDb(rows, segment_rows=segs))
    try:
        with TestClient(app) as client:
            res = client.get("/v1/biometrics", params={"start_date": "2026-10-01", "end_date": "2026-10-31"})
    finally:
        app.dependency_overrides = {}
    assert res.status_code == 200
    by_date = {r["date"]: r for r in res.json()["series"]}
    assert len(by_date["2026-10-31"]["stage_segments"]) == 48
    assert len(by_date["2026-10-01"]["stage_segments"]) == 48


def _window_rows(end: str, days: int) -> list[dict]:
    from datetime import date as _d, timedelta as _td

    last = _d.fromisoformat(end)
    return [{"date": (last - _td(days=i)).isoformat(), "hrv_rmssd": 50} for i in range(days)]


def test_default_page_reports_older_history_even_with_exactly_one_row_per_day(monkeypatch):
    """561 days of history, one row a day: the 60-day page holds exactly 60 rows, so
    'more rows than the limit' was never true and the app never paged past ~60 days."""
    from datetime import date as _d

    monkeypatch.setattr("app.services.time_utils.athlete_local_date", lambda *_a: _d(2026, 12, 9))
    rows = _window_rows("2026-12-09", 60) + [{"date": "2026-08-01", "hrv_rmssd": 40}]
    _override(_BiometricsDb(rows))
    try:
        with TestClient(app) as client:
            res = client.get("/v1/biometrics")
    finally:
        app.dependency_overrides = {}
    page = res.json()["page"]
    assert page["start_date"] == "2026-10-11"
    assert page["has_more"] is True
    # Pages from just after the newest older row, so a gap of empty days doesn't end paging.
    assert page["next_before"] == "2026-08-02"


def test_default_page_has_no_more_when_nothing_older(monkeypatch):
    from datetime import date as _d

    monkeypatch.setattr("app.services.time_utils.athlete_local_date", lambda *_a: _d(2026, 12, 9))
    _override(_BiometricsDb(_window_rows("2026-12-09", 30)))
    try:
        with TestClient(app) as client:
            res = client.get("/v1/biometrics")
    finally:
        app.dependency_overrides = {}
    assert res.json()["page"]["has_more"] is False
    assert res.json()["page"]["next_before"] is None
