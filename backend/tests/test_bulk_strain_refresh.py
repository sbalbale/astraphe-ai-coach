"""refresh_all_daily_strain_sync (bulk) writes what the per-day path wrote, in far fewer queries."""

from __future__ import annotations

import copy
import random
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from app.services import anchor_history, processing


def _norm(v: Any) -> Any:
    """Compare timestamps as instants (like Postgres), other values as-is."""
    if isinstance(v, str) and len(v) > 10 and "T" in v:
        try:
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return v
    return v


class _Query:
    def __init__(self, db: "_FakeDb", table: str):
        self.db, self.table = db, table
        self.filters: list = []
        self.op = "select"
        self.payload: Any = None
        self.on_conflict: str | None = None
        self._single = False
        self._range: tuple[int, int] | None = None
        self._limit: int | None = None
        self._orders: list[tuple[str, bool]] = []

    def select(self, *_a, **_k):
        return self

    def _f(self, col, fn):
        self.filters.append((col, fn))
        return self

    def eq(self, c, v):
        return self._f(c, lambda x: x is not None and _norm(x) == _norm(v))

    def gte(self, c, v):
        return self._f(c, lambda x: x is not None and _norm(x) >= _norm(v))

    def gt(self, c, v):
        return self._f(c, lambda x: x is not None and _norm(x) > _norm(v))

    def lte(self, c, v):
        return self._f(c, lambda x: x is not None and _norm(x) <= _norm(v))

    def lt(self, c, v):
        return self._f(c, lambda x: x is not None and _norm(x) < _norm(v))

    def order(self, col, desc=False):
        self._orders.append((col, desc))  # chained: a multi-column ORDER BY, like postgrest-py
        return self

    def range(self, a, b):
        self._range = (a, b)
        return self

    def limit(self, n):
        self._limit = n
        return self

    def maybe_single(self):
        self._single = True
        return self

    def update(self, payload):
        self.op, self.payload = "update", payload
        return self

    def upsert(self, payload, on_conflict=None):
        self.op, self.payload, self.on_conflict = "upsert", payload, on_conflict
        return self

    def _match(self) -> list[dict]:
        return [r for r in self.db.tables.setdefault(self.table, []) if all(fn(r.get(c)) for c, fn in self.filters)]

    def execute(self):
        self.db.calls.append((self.table, self.op))
        rows = self._match()
        if self.op == "update":
            for r in rows:
                r.update(self.payload)
            return SimpleNamespace(data=rows)
        if self.op == "upsert":
            keys = (self.on_conflict or "id").split(",")
            items = self.payload if isinstance(self.payload, list) else [self.payload]
            table = self.db.tables.setdefault(self.table, [])
            for item in items:
                hit = next((r for r in table if all(r.get(k) == item.get(k) for k in keys)), None)
                if hit is None:
                    table.append(dict(item))
                else:
                    hit.update(item)
            return SimpleNamespace(data=items)
        rows = [dict(r) for r in rows]
        for col, desc in reversed(self._orders):  # stable sorts, last key first
            rows.sort(key=lambda r: str(r.get(col) or ""), reverse=desc)
        if self._range:
            rows = rows[self._range[0] : self._range[1] + 1]
        if self._limit is not None:
            rows = rows[: self._limit]
        if self._single:
            return SimpleNamespace(data=rows[0] if rows else None)
        return SimpleNamespace(data=rows)


class _FakeDb:
    def __init__(self, tables: dict[str, list[dict]]):
        self.tables = tables
        self.calls: list[tuple[str, str]] = []

    def table(self, name):
        return _Query(self, name)


A = "athlete-1"
OFFSET = -300  # UTC-5: evening workouts land on the previous UTC day's local date


def _fixture(n_days: int = 60, seed: int = 7) -> dict[str, list[dict]]:
    rnd = random.Random(seed)
    start = date(2026, 1, 20)  # crosses month boundaries
    workouts, series, bio = [], [], []
    sports = ["run", "bike", "swim", "strength", "other"]
    for i in range(n_days):
        d = start + timedelta(days=i)
        for k in range(rnd.choice([0, 1, 1, 2])):
            hour = rnd.choice([6, 12, 19, 23])  # 23:00 local = 04:00 UTC next day
            local = datetime(d.year, d.month, d.day, hour, rnd.randint(0, 50), tzinfo=timezone(timedelta(minutes=OFFSET)))
            dur = rnd.randint(15, 120) * 60
            pcts = [rnd.randint(0, 40) for _ in range(5)]
            workouts.append({
                "id": f"w{i}-{k}", "athlete_id": A, "sport": rnd.choice(sports),
                "source": rnd.choice(["strava", "garmin"]), "rpe": rnd.choice([None, 4, 7]),
                "started_at": local.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                "ended_at": (local + timedelta(seconds=dur)).astimezone(timezone.utc).isoformat(),
                "duration_seconds": dur, "duplicate_of": None,
                **{f"hr_zone_{z}_pct": pcts[z - 1] for z in range(1, 6)},
            })
        if i % 9 == 4 and workouts:  # a piece of another workout: never counted
            workouts.append({**workouts[-1], "id": f"dup{i}", "duplicate_of": workouts[-1]["id"], "source": "whoop"})
        if i % 3 != 2:  # all-day heart rate most days (some rest days only have this)
            start_at = datetime(d.year, d.month, d.day, tzinfo=timezone(timedelta(minutes=OFFSET)))
            offsets = list(range(0, 86400, 120))
            bpm = [60 + rnd.randint(0, 80) for _ in offsets]
            for src in (["garmin", "whoop"] if i % 5 == 0 else ["garmin"]):
                series.append({
                    "athlete_id": A, "date": d.isoformat(), "source": src,
                    "start_at": start_at.isoformat(), "offsets_sec": offsets, "bpm": bpm, "resting_hr": 55,
                })
        if i % 4 == 3:  # a quiet day with a series below the rest floor: strain 0, no row
            series[-1]["bpm"] = [60 + (j % 3) * 5 for j in range(len(series[-1]["bpm"]))]
        if i % 2 == 0:  # biometrics rows for half the days, some with stale strain
            bio.append({"athlete_id": A, "date": d.isoformat(), "hrv_ms": 50 + i, "strain_score": rnd.choice([None, 5])})
    return {
        "athletes": [{"id": A, "timezone_offset_min": OFFSET, "max_hr": 190, "resting_hr": 55,
                      "date_of_birth": "1990-01-01", "lthr": 168}],
        "workouts": workouts,
        "heart_rate_series": series,
        "biometrics": bio,
    }


def _old_refresh_all(db: Any, athlete_id: str) -> dict[str, int]:
    """The pre-bulk implementation: every day through the per-day refresh."""
    rows = processing._fetch_all_rows(
        lambda: db.table("workouts").select("started_at").eq("athlete_id", athlete_id).order("started_at")
    )
    from app.services.time_utils import fetch_athlete_timezone_offset_min

    offset = fetch_athlete_timezone_offset_min(db, athlete_id)
    series_days = processing._fetch_all_rows(
        lambda: db.table("heart_rate_series").select("date").eq("athlete_id", athlete_id).order("date")
    )
    days = sorted(
        set(processing._workout_dates_for_athlete(rows, offset))
        | {date.fromisoformat(str(r["date"])[:10]) for r in series_days if r.get("date")}
    )
    for d in days:
        processing._refresh_daily_strain_for_day_sync(db, athlete_id, d, offset_min=offset, propagate_forward=False)
    return {"days": len(days)}


def _bio_by_date(db: _FakeDb) -> dict[str, dict]:
    return {r["date"]: r for r in db.tables["biometrics"]}


def test_bulk_refresh_writes_the_same_strain_as_the_per_day_path():
    tables = _fixture()
    old_db, new_db = _FakeDb(copy.deepcopy(tables)), _FakeDb(copy.deepcopy(tables))
    old = _old_refresh_all(old_db, A)
    new = processing.refresh_all_daily_strain_sync(new_db, A, propagate_forward=False)

    assert new == old and old["days"] > 40
    assert _bio_by_date(new_db) == _bio_by_date(old_db)
    # The fixture exercises every branch: rows updated, rows created, strain-0 days skipped.
    created = set(_bio_by_date(new_db)) - {r["date"] for r in tables["biometrics"]}
    assert created
    assert any(r.get("hrv_ms") and r.get("strain_score") for r in new_db.tables["biometrics"])


def test_bulk_refresh_query_count_is_bounded_not_per_day():
    tables = _fixture(n_days=365)
    old_db, new_db = _FakeDb(copy.deepcopy(tables)), _FakeDb(copy.deepcopy(tables))
    _old_refresh_all(old_db, A)
    processing.refresh_all_daily_strain_sync(new_db, A, propagate_forward=False)

    assert _bio_by_date(new_db) == _bio_by_date(old_db)
    assert len(old_db.calls) > 1000
    # workouts + offset + series dates + athlete, then per month (13 here): biometrics read,
    # one upsert and a series read per week.
    months = 13
    assert len(new_db.calls) <= 4 + months * (2 + 6), new_db.calls
    assert len(new_db.calls) * 10 < len(old_db.calls)


def test_second_bulk_refresh_writes_nothing():
    db = _FakeDb(_fixture(n_days=40))
    processing.refresh_all_daily_strain_sync(db, A, propagate_forward=False)
    db.calls.clear()
    processing.refresh_all_daily_strain_sync(db, A, propagate_forward=False)
    assert ("biometrics", "upsert") not in db.calls


def test_bulk_refresh_propagates_once_over_the_refreshed_span():
    db = _FakeDb(_fixture(n_days=20))
    with patch.object(processing, "_propagate_sleep_forward_sync") as prop:
        res = processing.refresh_all_daily_strain_sync(db, A)
    assert res["days"] > 0
    prop.assert_called_once()
    args, kwargs = prop.call_args
    assert args[:4] == (db, A, date(2026, 1, 20), OFFSET)
    assert kwargs["through"] >= date(2026, 2, 7)


def test_bulk_refresh_with_no_data_does_nothing():
    db = _FakeDb({"athletes": [{"id": A}], "workouts": [], "heart_rate_series": [], "biometrics": []})
    with patch.object(processing, "_propagate_sleep_forward_sync") as prop:
        assert processing.refresh_all_daily_strain_sync(db, A) == {"days": 0}
    prop.assert_not_called()


def test_ftp_rescore_no_longer_refreshes_strain():
    """Strain doesn't depend on FTP / threshold pace, so an anchor edit only rebuilds the PMC."""
    with patch.object(anchor_history, "rescore_tss", return_value=[("w1", 50.0, 60.0)]), patch.object(
        processing, "recalculate_tss_history"
    ) as pmc, patch.object(processing, "refresh_all_daily_strain_sync") as strain:
        assert anchor_history.rescore_and_rebuild(object(), A, date(2026, 11, 10)) == 1
    pmc.assert_called_once()
    strain.assert_not_called()


def test_bulk_refresh_pages_workouts_and_series_dates():
    """Reads past one page (tiny pages here) still see every row, in a stable order."""
    tables = _fixture(n_days=90)
    old_db, new_db = _FakeDb(copy.deepcopy(tables)), _FakeDb(copy.deepcopy(tables))
    _old_refresh_all(old_db, A)
    real = processing._fetch_all_rows
    with patch.object(processing, "_fetch_all_rows", lambda q, page_size=7: real(q, page_size=7)):
        res = processing.refresh_all_daily_strain_sync(new_db, A, propagate_forward=False)
    assert res["days"] > 80
    # Many pages for both reads: > 100 workouts and series rows at 7 a page.
    assert new_db.calls.count(("workouts", "select")) > 10
    assert _bio_by_date(new_db) == _bio_by_date(old_db)


def test_load_series_for_days_reads_only_the_wanted_span_and_falls_back_by_source():
    from app.services import heart_rate_series as hrs

    start_at = "2026-01-31T00:00:00+00:00"
    rows = [
        # Garmin (best source) stored no samples on Jan 31: WHOOP's series is used.
        {"athlete_id": A, "date": "2026-01-31", "source": "garmin", "start_at": start_at, "offsets_sec": [], "bpm": []},
        {"athlete_id": A, "date": "2026-01-31", "source": "whoop", "start_at": start_at,
         "offsets_sec": [0, 60], "bpm": [100, 110]},
        {"athlete_id": A, "date": "2026-02-02", "source": "garmin", "start_at": "2026-02-02T00:00:00+00:00",
         "offsets_sec": [0], "bpm": [90]},
    ]
    db = _FakeDb({"heart_rate_series": rows})
    seen: list[tuple] = []
    orig_lte = _Query.lte

    def lte(self, c, v):
        seen.append((c, v))
        return orig_lte(self, c, v)

    with patch.object(_Query, "lte", lte):
        out = hrs.load_series_for_days(db, A, [date(2026, 1, 31)])
    assert seen == [("date", "2026-01-31")]  # not a 7-day window into February
    assert set(out) == {date(2026, 1, 31)}
    assert out[date(2026, 1, 31)].source == "whoop"
