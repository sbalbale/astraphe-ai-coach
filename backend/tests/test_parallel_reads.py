"""
Dashboard / analysis / biometrics reads run concurrently and with explicit column lists.

The fake client below filters a small in-memory dataset like PostgREST would (select
columns, eq/gte/lte/lt, order, limit, range, maybe_single), so the endpoints produce real
payloads. The golden values were captured by running the same requests against the
code before the reads were parallelized; the responses must not change.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.dependencies import (
    get_current_athlete,
    get_current_gemini_analysis_model,
    get_current_user_tier,
    get_user_db,
)
from app.main import app
from app.services.time_utils import local_date_from_timezone_offset

ATHLETE = "00000000-0000-0000-0000-000000000001"
WORKOUT = "00000000-0000-0000-0000-0000000000aa"
DAY = date(2026, 11, 2)
TZ_OFFSET = -300


class FakeQuery:
    def __init__(self, db: "FakeDb", table: str):
        self.db = db
        self.table = table
        self.cols: list[str] | None = None
        self.filters: list[tuple[str, str, Any]] = []
        self.order_by: tuple[str, bool] | None = None
        self.limit_n: int | None = None
        self.range_ab: tuple[int, int] | None = None
        self.single = False
        self.write = False

    def select(self, cols: str = "*", **_k):
        self.cols = None if cols.strip() == "*" else [c.strip() for c in cols.split(",")]
        return self

    def _f(self, op, col, val):
        self.filters.append((op, col, val))
        return self

    def eq(self, col, val):
        return self._f("eq", col, val)

    def gte(self, col, val):
        return self._f("gte", col, val)

    def lte(self, col, val):
        return self._f("lte", col, val)

    def lt(self, col, val):
        return self._f("lt", col, val)

    def order(self, col, desc=False, **_k):
        self.order_by = (col, desc)
        return self

    def limit(self, n):
        self.limit_n = n
        return self

    def range(self, a, b):
        self.range_ab = (a, b)
        return self

    def maybe_single(self):
        self.single = True
        return self

    def upsert(self, *_a, **_k):
        self.write = True
        return self

    insert = update = upsert

    def execute(self):
        return self.db._execute(self)


class FakeDb:
    def __init__(
        self,
        tables: dict[str, list[dict]],
        delay_s: float = 0.0,
        parallel: tuple[int, int] | None = None,
        fail: dict[str, Any] | None = None,
        fail_after: dict[str, tuple[str, int]] | None = None,
    ):
        """parallel=(skip, n): calls skip..skip+n-1 each wait until all n are in flight, so a
        test can assert they were issued concurrently without depending on thread timing."""
        self.tables = tables
        self.delay_s = delay_s
        self.calls: list[tuple[str, list | None]] = []
        self._parallel = parallel
        self._barrier = threading.Barrier(parallel[1], timeout=5) if parallel else None
        self.barrier_broken = False
        # table -> exception raised on every read, or a list raised one per read (then rows).
        self.fail = dict(fail or {})
        # table -> (other table, n): hold this table's failure until `other` has been read
        # n times, so a test can order a failure after its siblings' reads deterministically.
        self.fail_after = dict(fail_after or {})
        self._lock = threading.Lock()
        self._read_cond = threading.Condition(self._lock)
        self._in_flight = 0
        self.max_in_flight = 0

    def table(self, name: str) -> FakeQuery:
        return FakeQuery(self, name)

    def _execute(self, q: FakeQuery):
        with self._lock:
            idx = len(self.calls)
            self.calls.append((q.table, q.cols))
            self._read_cond.notify_all()
            self._in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self._in_flight)
        try:
            if self._barrier is not None and self._parallel[0] <= idx < sum(self._parallel):
                try:
                    self._barrier.wait()
                except threading.BrokenBarrierError:
                    self.barrier_broken = True
            if self.delay_s:
                time.sleep(self.delay_s)
            err = self.fail.get(q.table)
            if isinstance(err, list):
                err = err.pop(0) if err else None
            if err is not None:
                gate = self.fail_after.get(q.table)
                if gate is not None:
                    other, n = gate
                    with self._read_cond:
                        if not self._read_cond.wait_for(lambda: self.reads(other) >= n, timeout=5):
                            raise AssertionError(f"{q.table} failure gate: {other} not read {n} times")
                raise err
            if q.write:
                return SimpleNamespace(data=[])
            rows = [dict(r) for r in self.tables.get(q.table, [])]
            for op, col, val in q.filters:
                val = str(val)
                if op == "eq":
                    rows = [r for r in rows if str(r.get(col)) == val]
                elif op == "gte":
                    rows = [r for r in rows if str(r.get(col)) >= val]
                elif op == "lte":
                    rows = [r for r in rows if str(r.get(col)) <= val]
                elif op == "lt":
                    rows = [r for r in rows if str(r.get(col)) < val]
            if q.order_by:
                col, desc = q.order_by
                rows.sort(key=lambda r: str(r.get(col) or ""), reverse=desc)
            if q.range_ab:
                rows = rows[q.range_ab[0] : q.range_ab[1] + 1]
            if q.limit_n is not None:
                rows = rows[: q.limit_n]
            if q.cols is not None:
                for r in rows:
                    for c in q.cols:
                        if c not in r:
                            raise AssertionError(f"column {q.table}.{c} does not exist")
                rows = [{c: r[c] for c in q.cols} for r in rows]
            if q.single:
                return SimpleNamespace(data=rows[0] if rows else None)
            return SimpleNamespace(data=rows)
        finally:
            with self._lock:
                self._in_flight -= 1

    def reads(self, table: str) -> int:
        return sum(1 for t, _ in self.calls if t == table)


_BIO_COLUMNS = (
    "id,athlete_id,date,hrv_rmssd,resting_hr,sleep_duration_min,sleep_score,sleep_deep_pct,sleep_rem_pct,"
    "sleep_light_pct,sleep_awake_pct,sleep_bedtime,sleep_wakeup,spo2_pct,skin_temp,skin_temp_deviation_c,"
    "recovery_score,readiness_score,strain_score,sleep_need_min,sleep_debt_min,source"
).split(",")


def make_tables(
    today_has_recovery: bool = True, fresh_carry: bool = False, cached: bool = False
) -> dict[str, list[dict]]:
    """fresh_carry: yesterday's row woke recently enough (< 36 h before the day ends) that a
    carry-forward is used, not reported stale. cached: a dashboard_summary cache row exists."""
    bio: list[dict] = []
    tss: list[dict] = []
    periods: list[dict] = []
    segs: list[dict] = []
    for i in range(45):
        d = DAY - timedelta(days=i)
        ds = d.isoformat()
        row = {c: None for c in _BIO_COLUMNS}
        row.update(
            id=f"bio-{i}",
            athlete_id=ATHLETE,
            date=ds,
            hrv_rmssd=55 + (i * 7) % 13,
            resting_hr=48 + (i * 3) % 7,
            sleep_duration_min=400 + (i * 11) % 90,
            sleep_score=60 + (i * 5) % 35,
            sleep_deep_pct=18.5,
            spo2_pct=96 + i % 3,
            skin_temp=33.1 + (i % 5) / 10,
            recovery_score=40 + (i * 9) % 55,
            readiness_score=50 + i % 40,
            strain_score=8 + i % 12,
            sleep_wakeup=f"{ds}T11:{i % 60:02d}:00+00:00",
            sleep_debt_min=(i * 13) % 120,
            source="garmin",
        )
        if i == 0 and not today_has_recovery:
            row["recovery_score"] = None
        if i == 1 and fresh_carry:
            row["sleep_wakeup"] = f"{DAY.isoformat()}T00:30:00+00:00"
        if i == 3:
            continue  # a gap day
        bio.append(row)
        tss.append({"athlete_id": ATHLETE, "date": ds, "daily_tss": 40 + (i * 17) % 80, "ctl": 50 + i * 0.3, "atl": 55 + (i % 7), "tsb": -5 + i % 9})
        periods.append({"id": f"p-{i}", "athlete_id": ATHLETE, "date": ds, "started_at": f"{ds}T03:00:00+00:00", "ended_at": f"{ds}T11:00:00+00:00", "kind": "main"})
        for k in range(3):
            segs.append({"athlete_id": ATHLETE, "date": ds, "stage": ["light", "deep", "rem"][k], "start_at": f"{ds}T0{3 + k}:00:00+00:00", "end_at": f"{ds}T0{4 + k}:00:00+00:00"})
    # Older history, outside a 30-day biometrics page, so has_more/next_before are set.
    old = {c: None for c in _BIO_COLUMNS}
    old.update(id="bio-old", athlete_id=ATHLETE, date=(DAY - timedelta(days=90)).isoformat())
    bio.append(old)
    workout = {
        "id": WORKOUT, "athlete_id": ATHLETE, "source": "strava", "external_id": "x", "sport": "run",
        "title": "Tempo", "started_at": "2026-11-01T12:00:00+00:00", "ended_at": "2026-11-01T13:00:00+00:00",
        "distance_m": 12000.0, "elevation_gain_m": 80.0, "avg_hr": 152, "max_hr": 178, "avg_power_w": 250,
        "norm_power_w": None, "avg_pace_sec_km": 300, "tss": 72.5, "if_value": 0.85, "strain_score": 14,
        "duration_seconds": 3600, "raw_strava_payload": {"big": "x" * 100}, "intervals": [{"a": 1}],
        "splits_metric": [{"s": 1}], "splits_standard": [{"s": 1}], "calories": 800.0,
    }
    laps = [
        {"id": f"lap-{j}", "workout_id": WORKOUT, "athlete_id": ATHLETE, "lap_index": j, "start_index": j * 600,
         "end_index": j * 600 + 599, "elapsed_time": 600, "moving_time": 590, "distance": 2000.0,
         "average_heartrate": 150.0, "max_heartrate": 165.0, "average_watts": None, "average_cadence": 88.0,
         "average_speed": 3.33, "total_elevation_gain": 12.0, "raw_lap": {"provider": "blob"}, "created_at": "2026-11-01T14:00:00+00:00"}
        for j in range(3)
    ]
    plans = [
        {"id": f"plan-{j}", "athlete_id": ATHLETE, "planned_date": (DAY + timedelta(days=j)).isoformat(), "sport": "run",
         "title": f"Run {j}", "description": None if j == 1 else "easy", "duration_min": 45 if j else None,
         "target_tss": 50, "target_zones": None, "status": "planned", "completed_workout_id": None,
         "generated_by": "astraphe_ai", "created_at": "2026-10-01T00:00:00+00:00", "primary_zone": None,
         "structure": {"steps": []}, "link_source": None, "dismissed_workout_ids": []}
        for j in range(3)
    ]
    return {
        "athletes": [{"id": ATHLETE, "timezone_offset_min": TZ_OFFSET}],
        "biometrics": bio,
        "tss_history": tss,
        "sleep_periods": periods,
        "sleep_stage_segments": segs,
        "workouts": [workout],
        "activity_laps": laps,
        "training_plans": plans,
        "athlete_analyses": [
            {"athlete_id": ATHLETE, "analysis_type": "dashboard_summary", "scope_key": DAY.isoformat(),
             "fingerprint": "older-fingerprint", "content": "Cached rule-based summary.", "model": "fallback",
             "updated_at": "2026-11-02T08:00:00+00:00"}
        ] if cached else [],
    }


@pytest.fixture
def client_for():
    def _make(db: FakeDb, tier: str = "free") -> TestClient:
        app.dependency_overrides[get_current_athlete] = lambda: ATHLETE
        app.dependency_overrides[get_current_user_tier] = lambda: tier
        app.dependency_overrides[get_current_gemini_analysis_model] = lambda: "m"
        app.dependency_overrides[get_user_db] = lambda: db
        return TestClient(app)

    yield _make
    app.dependency_overrides = {}


def _analysis(c: TestClient, path: str) -> dict:
    r = c.get(path)
    assert r.status_code == 200, r.text
    return r.json()["analysis"]


GOLDEN = json.loads((Path(__file__).parent / "data" / "parallel_reads_golden.json").read_text())
_D = DAY.isoformat()
# name -> (make_tables kwargs, path, tier). GOLDEN holds each response as the serial
# implementation (before the reads ran concurrently) returned it for the same fake data.
_CARRY = {"today_has_recovery": False}
_FRESH = {"today_has_recovery": False, "fresh_carry": True}
REQUESTS = {
    "dashboard": ({}, f"/v1/analysis/dashboard-summary?day={_D}", "free"),
    "dashboard_carry": (_CARRY, f"/v1/analysis/dashboard-summary?day={_D}", "free"),
    "dashboard_fresh_carry": (_FRESH, f"/v1/analysis/dashboard-summary?day={_D}", "free"),
    "dashboard_cached": ({"cached": True}, f"/v1/analysis/dashboard-summary?day={_D}", "free"),
    "recovery": ({}, f"/v1/analysis/recovery?day={_D}", "free"),
    "recovery_carry": (_CARRY, f"/v1/analysis/recovery?day={_D}", "free"),
    "recovery_fresh_carry": (_FRESH, f"/v1/analysis/recovery?day={_D}", "free"),
    "sleep": ({}, f"/v1/analysis/sleep?day={_D}", "free"),
    "strain": ({}, f"/v1/analysis/strain?day={_D}", "free"),
    "strain_carry": (_CARRY, f"/v1/analysis/strain?day={_D}", "free"),
    "strain_fresh_carry": (_FRESH, f"/v1/analysis/strain?day={_D}", "free"),
    "training_load": ({}, f"/v1/analysis/training-load?end_day={_D}", "free"),
    "workout": ({}, f"/v1/analysis/workout/{WORKOUT}", "free"),
    "biometrics": ({}, "/v1/biometrics?limit=10", "free"),
    "biometrics_range": ({}, f"/v1/biometrics?start_date=2026-10-27&end_date={_D}", "free"),
    "plan": ({}, f"/v1/plan?start_date={_D}&end_date={(DAY + timedelta(days=7)).isoformat()}", "premium"),
}


@pytest.mark.parametrize("name", sorted(REQUESTS))
def test_responses_unchanged(client_for, monkeypatch, name):
    from app.routers import analysis
    from app.services import time_utils

    monkeypatch.setattr(time_utils, "athlete_local_date", lambda *_a: DAY)
    # DAY is fixed; keep ?day= in range however far today has moved past it.
    monkeypatch.setattr(analysis, "_MAX_DAYS_BACK", 100_000)
    kwargs, path, tier = REQUESTS[name]
    db = FakeDb(make_tables(**kwargs))
    with client_for(db, tier) as c:
        r = c.get(path)
    assert r.status_code == 200, r.text
    assert r.json() == GOLDEN[name]


def test_laps_drop_only_raw_lap(client_for):
    db = FakeDb(make_tables())
    with client_for(db) as c:
        r = c.get(f"/v1/activities/{WORKOUT}/laps")
    assert r.status_code == 200
    assert r.json() == [{k: v for k, v in lap.items() if k != "raw_lap"} for lap in GOLDEN["laps"]]
    assert all("raw_lap" in lap for lap in GOLDEN["laps"])


def test_dashboard_summary_reads_timezone_once_and_runs_reads_concurrently(client_for):
    # After the one timezone read: biometrics today + baseline, tss prior day + window, cache.
    db = FakeDb(make_tables(), parallel=(1, 5))
    with client_for(db) as c:
        default_day = _analysis(c, "/v1/analysis/dashboard-summary")
    assert db.calls[0][0] == "athletes" and db.reads("athletes") == 1
    assert not db.barrier_broken

    # Same payload as asking for the athlete's local today explicitly.
    local_today = local_date_from_timezone_offset(TZ_OFFSET).isoformat()
    db2 = FakeDb(make_tables())
    with client_for(db2) as c:
        explicit = _analysis(c, f"/v1/analysis/dashboard-summary?day={local_today}")
    assert default_day == explicit
    assert db2.reads("athletes") == 1  # the recovery-age lookup, still only once


@pytest.mark.parametrize("kind", ["recovery", "sleep", "strain"])
def test_biometric_analyses_read_timezone_once(client_for, kind):
    db = FakeDb(make_tables(today_has_recovery=False))
    with client_for(db) as c:
        _analysis(c, f"/v1/analysis/{kind}")
    assert db.reads("athletes") == 1


def test_workout_analysis_does_not_read_raw_payloads(client_for):
    db = FakeDb(make_tables())
    with client_for(db) as c:
        _analysis(c, f"/v1/analysis/workout/{WORKOUT}")
    cols = next(cols for t, cols in db.calls if t == "workouts")
    assert cols is not None and not {"raw_strava_payload", "intervals", "splits_metric"} & set(cols)
    # The power / elevation columns stay selected for the analysis context.
    assert {"avg_power_w", "norm_power_w", "elevation_gain_m"} <= set(cols)


def test_biometrics_cache_miss_reads_run_concurrently(client_for, monkeypatch):
    from app.services import time_utils

    monkeypatch.setattr(time_utils, "athlete_local_date", lambda *_a: DAY)
    # Page, older-row probe, sleep periods, stage segments.
    db = FakeDb(make_tables(), parallel=(0, 4))
    with client_for(db) as c:
        assert c.get("/v1/biometrics?limit=10").status_code == 200
    assert len(db.calls) == 4 and not db.barrier_broken


# --- failure handling -----------------------------------------------------------------

_TRANSIENT = "connection reset by peer"  # dependencies._is_transient_db_error retries this


def test_gather_or_cancel_cancels_siblings_and_reraises_first_error():
    import asyncio

    from app.core.aio import gather_or_cancel

    sibling_cancelled = asyncio.Event()

    async def slow():
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            sibling_cancelled.set()
            raise

    async def boom():
        await asyncio.sleep(0)
        raise KeyError("first")

    async def later_failure():
        await asyncio.sleep(0.01)
        raise ValueError("second")  # must be consumed, not logged as never retrieved

    async def main():
        with pytest.raises(KeyError):
            await gather_or_cancel(slow(), boom(), later_failure())
        assert sibling_cancelled.is_set()
        assert await gather_or_cancel(asyncio.sleep(0, "a"), asyncio.sleep(0, "b")) == ["a", "b"]

    asyncio.run(main())


def test_failed_read_stops_sibling_retries(client_for, monkeypatch):
    """A non-transient failure ends the request; the siblings' transient retries must not
    keep hitting the database afterwards (plain gather left them running).

    The order is pinned so the test doesn't depend on thread timing: the biometrics reads
    fail only after both tss reads have made their first attempt, and the retry backoff is
    long enough that the cancellation always lands while the tss reads are still waiting
    to retry."""
    from app import dependencies

    monkeypatch.setattr(dependencies, "_TRANSIENT_DB_BACKOFF_S", (1.0, 1.0, 1.0))
    db = FakeDb(
        make_tables(),
        fail={"biometrics": ValueError("boom"), "tss_history": RuntimeError(_TRANSIENT)},
        fail_after={"biometrics": ("tss_history", 2)},
    )
    client_for(db)  # installs the overrides
    with TestClient(app, raise_server_exceptions=False) as c:
        r = c.get(f"/v1/analysis/dashboard-summary?day={DAY.isoformat()}")
        assert r.status_code == 500
        time.sleep(1.3)  # past the 1 s backoff, when an uncancelled retry would have run
        # One attempt each for the prior-day and 7-day tss reads, no retries.
        assert db.reads("tss_history") == 2


def test_dashboard_cache_read_failure_serves_fallback(client_for, monkeypatch):
    from fastapi import HTTPException

    from app.routers import analysis

    def cache_read_times_out(*_a, **_k):
        raise HTTPException(status_code=503, detail="Database request timed out, please retry.")

    monkeypatch.setattr(analysis, "get_cached_analysis", cache_read_times_out)
    db = FakeDb(make_tables())
    with client_for(db) as c:
        out = _analysis(c, f"/v1/analysis/dashboard-summary?day={DAY.isoformat()}")
    assert out["fallback"] is True and out["content"] == GOLDEN["dashboard"]["analysis"]["content"]


def test_dashboard_cache_read_timeout_serves_fallback(client_for, monkeypatch):
    from app.routers import analysis

    monkeypatch.setattr(analysis, "_DASHBOARD_CACHE_READ_TIMEOUT_S", 0.05)
    monkeypatch.setattr(analysis, "get_cached_analysis", lambda *_a, **_k: time.sleep(0.5))
    db = FakeDb(make_tables())
    with client_for(db) as c:
        out = _analysis(c, f"/v1/analysis/dashboard-summary?day={DAY.isoformat()}")
    assert out["fallback"] is True


def test_timezone_read_retries_transient_errors(client_for):
    db = FakeDb(make_tables(), fail={"athletes": [RuntimeError(_TRANSIENT)]})
    with client_for(db) as c:
        default_day = _analysis(c, "/v1/analysis/dashboard-summary")
    assert db.reads("athletes") == 2  # retried, not silently treated as UTC
    local_today = local_date_from_timezone_offset(TZ_OFFSET).isoformat()
    with client_for(FakeDb(make_tables())) as c:
        assert default_day == _analysis(c, f"/v1/analysis/dashboard-summary?day={local_today}")


def test_timezone_read_failure_falls_back_to_utc(client_for):
    db = FakeDb(make_tables(), fail={"athletes": ValueError("athletes read failed")})
    with client_for(db) as c:
        out = _analysis(c, f"/v1/analysis/dashboard-summary?day={DAY.isoformat()}")
    assert out["fallback"] is True


# AST-33: the Today readiness card (the app's /v1/biometrics series) and the dashboard summary
# load separately. The summary names the biometrics row it quotes, so the app can withhold it
# when the card doesn't have that row (not loaded yet, failed, or an older cached series).
@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({}, _D),  # today's own row
        (_FRESH, (DAY - timedelta(days=1)).isoformat()),  # last night's row carried forward
        (_CARRY, None),  # only a stale row: the summary quotes no recovery numbers
    ],
)
def test_dashboard_summary_names_the_recovery_row_it_quotes(client_for, monkeypatch, kwargs, expected):
    from app.routers import analysis

    monkeypatch.setattr(analysis, "_MAX_DAYS_BACK", 100_000)
    db = FakeDb(make_tables(**kwargs))
    with client_for(db) as c:
        fresh = _analysis(c, f"/v1/analysis/dashboard-summary?day={_D}")
    assert fresh["recovery_date"] == expected

    # Cached text written from this same context quotes the same row.
    tables = make_tables(**kwargs)
    tables["athlete_analyses"] = [
        {"athlete_id": ATHLETE, "analysis_type": "dashboard_summary", "scope_key": _D,
         "fingerprint": fresh["fingerprint"], "content": "Cached summary.", "model": "fallback",
         "updated_at": "2026-11-02T08:00:00+00:00"}
    ]
    with client_for(FakeDb(tables)) as c:
        cached = _analysis(c, f"/v1/analysis/dashboard-summary?day={_D}")
    assert cached["cached"] is True and cached["stale"] is False
    assert cached["recovery_date"] == expected


def test_stale_cached_dashboard_summary_does_not_claim_a_recovery_row(client_for, monkeypatch):
    # Text cached from an older context (e.g. before last night synced) may quote another
    # day's numbers, so it can't be vouched for as today's.
    from app.routers import analysis

    monkeypatch.setattr(analysis, "_MAX_DAYS_BACK", 100_000)
    with client_for(FakeDb(make_tables(cached=True))) as c:
        a = _analysis(c, f"/v1/analysis/dashboard-summary?day={_D}")
    assert a["stale"] is True
    assert a["recovery_date"] is None
