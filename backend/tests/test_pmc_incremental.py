"""Incremental PMC rebuild (recalculate_tss_history(since=...)) matches the full rebuild."""

from __future__ import annotations

import copy
import random
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.services import processing

SOURCES = ("strava", "garmin", "whoop", "manual")
SPORTS = ("run", "bike", "swim")


class _Query:
    def __init__(self, db: "FakeDb", table: str):
        self.db = db
        self.table = table
        self.filters: list = []
        self.op = "select"
        self.payload = None
        self.order_col = None
        self.rng = None
        self.is_single = False

    def select(self, *_a, **_k):
        return self

    def eq(self, col, val):
        self.filters.append(lambda r: r.get(col) == val)
        return self

    def gte(self, col, val):
        self.filters.append(lambda r: r.get(col) is not None and _cmp_key(r.get(col)) >= _cmp_key(val))
        return self

    def lt(self, col, val):
        self.filters.append(lambda r: r.get(col) is not None and _cmp_key(r.get(col)) < _cmp_key(val))
        return self

    def limit(self, n):
        self.rng = (0, n - 1)
        return self

    def order(self, col, desc=False):
        self.order_col = (col, desc)
        return self

    def range(self, a, b):
        self.rng = (a, b)
        return self

    def single(self):
        self.is_single = True
        return self

    def delete(self):
        self.op = "delete"
        return self

    def upsert(self, records, **_k):
        self.op = "upsert"
        self.payload = records
        return self

    def _rows(self):
        return [r for r in self.db.tables.setdefault(self.table, []) if all(f(r) for f in self.filters)]

    def execute(self):
        rows = self.db.tables.setdefault(self.table, [])
        if self.op == "delete":
            gone = {id(r) for r in self._rows()}
            self.db.tables[self.table] = [r for r in rows if id(r) not in gone]
            return SimpleNamespace(data=None)
        if self.op == "upsert":
            self.db.upserted += len(self.payload)
            by_date = {r["date"]: r for r in rows if r["athlete_id"] == "a1"}
            for rec in self.payload:
                if rec["date"] in by_date:
                    by_date[rec["date"]].update(rec)
                else:
                    rows.append(dict(rec))
            return SimpleNamespace(data=None)
        out = self._rows()
        if self.order_col:
            col, desc = self.order_col
            out = sorted(out, key=lambda r: _cmp_key(r.get(col)), reverse=desc)
        if self.rng:
            out = out[self.rng[0] : self.rng[1] + 1]
        self.db.rows_read += len(out)
        if self.is_single:
            return SimpleNamespace(data=dict(out[0]) if out else None)
        return SimpleNamespace(data=[dict(r) for r in out])


def _cmp_key(v):
    s = str(v or "")
    if "T" in s:  # timestamps: compare as instants
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    return s


class FakeDb:
    def __init__(self, workouts, offset_min=0):
        self.tables = {
            "workouts": [dict(w) for w in workouts],
            "athletes": [{"id": "a1", "timezone_offset_min": offset_min}],
            "tss_history": [],
        }
        self.rows_read = 0
        self.upserted = 0

    def table(self, name):
        return _Query(self, name)

    def history(self):
        return {
            r["date"]: (r["daily_tss"], r["ctl"], r["atl"], r["tsb"])
            for r in self.tables["tss_history"]
            if r["athlete_id"] == "a1"
        }


def _random_workouts(rng: random.Random, today: date, n_days: int) -> list[dict]:
    rows = []
    start = today - timedelta(days=n_days)
    for i in range(n_days + 1):
        d = start + timedelta(days=i)
        for _ in range(rng.choice((0, 0, 1, 1, 1, 2))):
            t = datetime(d.year, d.month, d.day, rng.randint(0, 23), rng.randint(0, 59), tzinfo=timezone.utc)
            dur = rng.randint(1200, 10800)
            src = rng.choice(SOURCES)
            sport = rng.choice(SPORTS)
            w = {
                "athlete_id": "a1",
                "started_at": t.isoformat().replace("+00:00", "Z"),
                "tss": round(rng.uniform(0, 250), 2) if rng.random() > 0.05 else None,
                "sport": sport,
                "source": src,
                "duration_seconds": dur,
                "ended_at": (t + timedelta(seconds=dur)).isoformat(),
                "duplicate_of": None,
                "created_at": "2020-01-01T00:00:00+00:00",
            }
            rows.append(w)
            if rng.random() < 0.3:  # the same session from another source
                twin = dict(w)
                twin["source"] = rng.choice([s for s in SOURCES if s != src])
                twin["started_at"] = (t + timedelta(seconds=rng.randint(-60, 60))).isoformat()
                twin["tss"] = round(rng.uniform(0, 250), 2)
                if rng.random() < 0.3:
                    twin["duplicate_of"] = "x"
                rows.append(twin)
    return rows


def _mutate(rng: random.Random, workouts: list[dict], today: date) -> tuple[list[dict], list]:
    """Edit / add / delete / move one workout; returns new rows and the touched start instants."""
    rows = [dict(w) for w in workouts]
    kind = rng.choice(("edit", "add", "delete", "move"))
    recent = [w for w in rows if w["started_at"] >= (today - timedelta(days=rng.choice((3, 5, 30, 200)))).isoformat()]
    if kind == "add" or not recent:
        d = today - timedelta(days=rng.randint(0, 60))
        t = datetime(d.year, d.month, d.day, rng.randint(0, 23), tzinfo=timezone.utc)
        rows.append(
            {
                "athlete_id": "a1",
                "started_at": t.isoformat(),
                "tss": round(rng.uniform(1, 200), 2),
                "sport": "run",
                "source": "manual",
                "duration_seconds": 3600,
                "ended_at": (t + timedelta(hours=1)).isoformat(),
                "duplicate_of": None,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        return rows, [t]
    w = rng.choice(recent)
    old = w["started_at"]
    if kind == "edit":
        w["tss"] = round(rng.uniform(0, 300), 2)
        return rows, [old]
    if kind == "delete":
        rows.remove(w)
        return rows, [old]
    new = datetime.fromisoformat(old.replace("Z", "+00:00")) + timedelta(hours=rng.randint(-72, 72))
    w["started_at"] = new.isoformat()
    return rows, [old, new]


@pytest.mark.parametrize("seed", range(40))
def test_incremental_rebuild_matches_full_rebuild(seed):
    rng = random.Random(seed)
    offset = rng.choice((0, -480, -300, 60, 330, 600, 840, -720))
    today = (datetime.now(timezone.utc) + timedelta(minutes=offset)).date()
    workouts = _random_workouts(rng, today, rng.choice((10, 45, 120, 400)))

    db = FakeDb(workouts, offset)
    processing._recalculate_tss_history("a1", db)
    mutated, instants = _mutate(rng, workouts, today)
    db.tables["workouts"] = [dict(w) for w in mutated]

    full = FakeDb([])
    full.tables = copy.deepcopy(db.tables)
    processing._recalculate_tss_history("a1", full)

    since = processing.pmc_since_for_instants(*instants)
    processing._recalculate_tss_history("a1", db, since=since)

    got, want = db.history(), full.history()
    assert got.keys() == want.keys()
    for k in want:
        assert got[k] == pytest.approx(want[k], abs=1e-6), k

    # A fresh rebuild into an empty table agrees too (over the days it writes).
    fresh = FakeDb(mutated, offset)
    processing._recalculate_tss_history("a1", fresh)
    for k, v in fresh.history().items():
        assert got[k] == pytest.approx(v, abs=1e-6), k


def test_incremental_rebuild_reads_and_writes_only_recent_days():
    rng = random.Random(7)
    today = datetime.now(timezone.utc).date()
    workouts = _random_workouts(rng, today, 3 * 365)
    db = FakeDb(workouts)
    processing._recalculate_tss_history("a1", db)
    edited = next(w for w in reversed(db.tables["workouts"]) if w["started_at"] < (today - timedelta(days=4)).isoformat())
    edited["tss"] = round((edited["tss"] or 0) + 37.5, 2)

    db.rows_read = db.upserted = 0
    processing._recalculate_tss_history("a1", db, since=processing.pmc_since_for_instants(edited["started_at"]))
    n_history = len(db.tables["tss_history"])
    assert db.rows_read < n_history + 50  # history + a few days of workouts, not every workout
    assert 0 < db.upserted <= 10


def test_full_rebuild_skips_unchanged_rows():
    rng = random.Random(3)
    today = datetime.now(timezone.utc).date()
    db = FakeDb(_random_workouts(rng, today, 200))
    processing._recalculate_tss_history("a1", db)
    db.upserted = 0
    processing._recalculate_tss_history("a1", db)
    assert db.upserted == 0


def test_incremental_falls_back_to_full_rebuild_with_a_gap():
    rng = random.Random(5)
    today = datetime.now(timezone.utc).date()
    workouts = _random_workouts(rng, today, 100)
    db = FakeDb(workouts)
    processing._recalculate_tss_history("a1", db)
    gap_day = (today - timedelta(days=50)).isoformat()
    db.tables["tss_history"] = [r for r in db.tables["tss_history"] if r["date"] != gap_day]
    expected = FakeDb(workouts)
    processing._recalculate_tss_history("a1", expected)

    processing._recalculate_tss_history("a1", db, since=today - timedelta(days=3))
    assert db.history() == expected.history()


def test_pmc_since_for_instants():
    assert processing.pmc_since_for_instants("2026-05-20T01:00:00Z", datetime(2026, 5, 22, tzinfo=timezone.utc)) == date(2026, 5, 19)
    assert processing.pmc_since_for_instants(None) is None
    assert processing.pmc_since_for_instants("garbage") is None


def _history_after(db_rows, offset, since, mutate=None):
    db = FakeDb(db_rows, offset)
    processing._recalculate_tss_history("a1", db)
    if mutate:
        mutate(db)
    expected = FakeDb([])
    expected.tables = copy.deepcopy(db.tables)
    processing._recalculate_tss_history("a1", expected)
    processing._recalculate_tss_history("a1", db, since=since)
    return db, expected


def test_incremental_falls_back_after_a_timezone_change():
    """A workout near local midnight moves day with the new offset: no double count."""
    today = datetime.now(timezone.utc).date()
    t = datetime(today.year, today.month, today.day, 3, 30, tzinfo=timezone.utc) - timedelta(days=10)
    rows = [
        {"athlete_id": "a1", "started_at": (t - timedelta(days=d)).isoformat(), "tss": 50.0 + d,
         "sport": "run", "source": "manual", "duration_seconds": 3600, "duplicate_of": None,
         "created_at": "2020-01-01T00:00:00+00:00"}
        for d in range(0, 120, 2)
    ]

    def to_plus_60(db):
        db.tables["athletes"][0]["timezone_offset_min"] = 60

    since = t.date()  # the workout was local t.date() - 1 at -300, is t.date() at +60
    db, expected = _history_after(rows, -300, since, to_plus_60)
    assert db.history() == expected.history()


def test_incremental_falls_back_with_seed_rows_before_the_first_workout():
    rng = random.Random(11)
    today = datetime.now(timezone.utc).date()
    rows = _random_workouts(rng, today, 100)

    def add_seed_rows(db):
        first = min(r["date"] for r in db.tables["tss_history"])
        d0 = date.fromisoformat(first)
        for i in range(1, 30):
            db.tables["tss_history"].append(
                {"athlete_id": "a1", "date": (d0 - timedelta(days=i)).isoformat(), "daily_tss": 40.0, "ctl": 40.0, "atl": 40.0, "tsb": 0.0}
            )

    db, expected = _history_after(rows, 0, today - timedelta(days=5), add_seed_rows)
    assert db.history() == expected.history()


def test_incremental_falls_back_when_an_earlier_workout_was_just_inserted():
    rng = random.Random(13)
    today = datetime.now(timezone.utc).date()
    rows = _random_workouts(rng, today, 100)
    t = datetime(today.year, today.month, today.day, 12, tzinfo=timezone.utc) - timedelta(days=30)

    def insert_without_rebuild(db):  # another replica's rebuild hasn't written yet
        db.tables["workouts"].append(
            {"athlete_id": "a1", "started_at": t.isoformat(), "tss": 120.0, "sport": "run", "source": "manual",
             "duration_seconds": 3600, "duplicate_of": None, "created_at": datetime.now(timezone.utc).isoformat()}
        )

    db, expected = _history_after(rows, 0, today - timedelta(days=3), insert_without_rebuild)
    assert db.history() == expected.history()


# ---------------------------------------------------------------------------
# Shared (Redis) lock across API replicas
# ---------------------------------------------------------------------------

import contextlib  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402


class FakeRedis:
    def __init__(self, fail=False):
        self.store: dict[str, str] = {}
        self.fail = fail
        self.mu = threading.Lock()

    def set(self, key, value, nx=False, px=None):
        if self.fail:
            raise ConnectionError("redis down")
        with self.mu:
            if nx and key in self.store:
                return None
            self.store[key] = value
            return True

    def eval(self, _script, _n, key, token):
        with self.mu:
            if self.store.get(key) == token:
                del self.store[key]
                return 1
            return 0


def _as_replicas(monkeypatch, redis):
    """Every call acts like its own API replica: no shared in-process lock, one Redis."""
    import app.core.body_cache as body_cache
    import app.core.redis as core_redis

    monkeypatch.setattr(processing, "_pmc_local_lock", lambda *_a: contextlib.nullcontext(True))
    monkeypatch.setattr(core_redis, "get_sync_redis", lambda: redis)
    monkeypatch.setattr(body_cache, "bump_body_cache_sync", lambda _a: None)
    monkeypatch.setattr(processing, "_PMC_LOCK_POLL_S", 0.01)


def _race(monkeypatch, redis):
    """Replica A deletes a workout and its rebuild is about to write; replica B edits a later
    workout and rebuilds meanwhile. Returns (final history, a fresh full rebuild's)."""
    _as_replicas(monkeypatch, redis)
    rng = random.Random(21)
    today = datetime.now(timezone.utc).date()
    db = FakeDb(_random_workouts(rng, today, 300))
    processing._recalculate_tss_history("a1", db)

    day_a = (today - timedelta(days=200)).isoformat()
    day_b = (today - timedelta(days=170)).isoformat()
    w1 = next(w for w in db.tables["workouts"] if w["started_at"][:10] == day_a and w["tss"])
    w2 = next(w for w in db.tables["workouts"] if w["started_at"][:10] == day_b and not w["duplicate_of"])

    a_paused, go_a = threading.Event(), threading.Event()
    real_table = db.table

    def table(name):  # A's upsert waits until told to go
        q = real_table(name)
        if name == "tss_history" and threading.current_thread().name == "replica-a":
            real_upsert = q.upsert

            def upsert(records, **k):
                a_paused.set()
                go_a.wait(5)
                return real_upsert(records, **k)

            q.upsert = upsert
        return q

    db.table = table
    db.tables["workouts"].remove(w1)
    a = threading.Thread(
        name="replica-a",
        target=processing.recalculate_tss_history,
        args=("a1", db),
        kwargs={"since": processing.pmc_since_for_instants(w1["started_at"])},
    )
    a.start()
    assert a_paused.wait(5)
    w2["tss"] = round((w2["tss"] or 0) + 55, 2)  # an edit: created_at unchanged
    b = threading.Thread(
        name="replica-b",
        target=processing.recalculate_tss_history,
        args=("a1", db),
        kwargs={"since": processing.pmc_since_for_instants(w2["started_at"])},
    )
    b.start()
    time.sleep(0.2)  # B has read and written by now, unless it waits on the lock
    go_a.set()
    a.join(10)
    b.join(10)

    expected = FakeDb([])
    expected.tables = copy.deepcopy(db.tables)
    expected.tables["tss_history"] = []
    processing._recalculate_tss_history("a1", expected)
    return db.history(), expected.history()


def test_cross_replica_delete_and_edit_race_matches_full_rebuild(monkeypatch):
    got, want = _race(monkeypatch, FakeRedis())
    assert got.keys() == want.keys()
    bad = [k for k in want if got[k] != pytest.approx(want[k], abs=1e-6)]
    assert not bad


def test_cross_replica_race_is_wrong_without_the_shared_lock(monkeypatch):
    """The race the lock prevents (B reads A's stale prefix), shown by bypassing it."""
    monkeypatch.setattr(processing, "_pmc_shared_lock", lambda *_a, **_k: contextlib.nullcontext(True))
    got, want = _race(monkeypatch, FakeRedis())
    assert any(got[k] != pytest.approx(want[k], abs=1e-6) for k in want)


def _spy_since(monkeypatch):
    seen = []
    monkeypatch.setattr(processing, "_recalculate_tss_history", lambda _a, _db, since=None: seen.append(since))
    return seen


def test_redis_down_runs_a_full_rebuild(monkeypatch):
    _as_replicas(monkeypatch, FakeRedis(fail=True))
    seen = _spy_since(monkeypatch)
    processing.recalculate_tss_history("a1", object(), since=date(2026, 1, 1))
    assert seen == [None]


def test_redis_unset_runs_a_full_rebuild(monkeypatch):
    _as_replicas(monkeypatch, None)
    seen = _spy_since(monkeypatch)
    processing.recalculate_tss_history("a1", object(), since=date(2026, 1, 1))
    assert seen == [None]


def test_lock_held_briefly_waits_then_runs_incremental(monkeypatch):
    redis = FakeRedis()
    _as_replicas(monkeypatch, redis)
    seen = _spy_since(monkeypatch)
    redis.store["pmc_lock:a1"] = "other-replica"
    threading.Timer(0.1, lambda: redis.eval("", 1, "pmc_lock:a1", "other-replica")).start()
    processing.recalculate_tss_history("a1", object(), since=date(2026, 1, 1))
    assert seen == [date(2026, 1, 1)]
    assert "pmc_lock:a1" not in redis.store  # released


def test_lock_held_past_the_wait_runs_a_full_rebuild(monkeypatch):
    redis = FakeRedis()
    _as_replicas(monkeypatch, redis)
    monkeypatch.setattr(processing, "_PMC_LOCK_WAIT_BACKGROUND_S", 0.05)
    seen = _spy_since(monkeypatch)
    redis.store["pmc_lock:a1"] = "other-replica"
    processing.recalculate_tss_history("a1", object(), since=date(2026, 1, 1))
    assert seen == [None]
    assert redis.store["pmc_lock:a1"] == "other-replica"  # not ours to release


def test_local_lock_map_is_emptied():
    with processing._pmc_local_lock("a1"):
        assert "a1" in processing._PMC_LOCKS
    assert "a1" not in processing._PMC_LOCKS


def test_background_callers_wait_longer_for_the_lock(monkeypatch):
    waits = []

    @contextlib.contextmanager
    def spy_lock(_athlete_id, deadline, enabled=True):
        waits.append(round(deadline - time.monotonic()))
        yield True

    import app.core.body_cache as body_cache

    monkeypatch.setattr(body_cache, "bump_body_cache_sync", lambda _a: None)
    monkeypatch.setattr(processing, "_pmc_shared_lock", spy_lock)
    monkeypatch.setattr(processing, "_recalculate_tss_history", lambda *_a, **_k: None)
    processing.recalculate_tss_history("a1", object(), since=date(2026, 1, 1))
    processing.recalculate_tss_history("a1", object())
    assert waits == [processing._PMC_LOCK_WAIT_BACKGROUND_S, processing._PMC_LOCK_WAIT_S]
    assert processing._PMC_LOCK_WAIT_BACKGROUND_S >= 30


def test_local_workout_day_converts_offsets_to_utc_first():
    w = {"started_at": "2026-05-20T01:00:00+02:00"}  # 2026-05-19 23:00 UTC
    assert processing._local_workout_day(w, 0) == date(2026, 5, 19)
    assert processing._local_workout_day(w, 120) == date(2026, 5, 20)
    assert processing._local_workout_day({"started_at": "2026-05-20T01:00:00"}, 0) == date(2026, 5, 20)


def test_pmc_row_with_nan_counts_as_changed():
    record = {"daily_tss": 1.0, "ctl": 2.0, "atl": 3.0, "tsb": -1.0}
    assert processing._pmc_row_unchanged(dict(record), record)
    assert not processing._pmc_row_unchanged({**record, "ctl": float("nan")}, record)
    assert not processing._pmc_row_unchanged(dict(record), {**record, "atl": float("nan")})


def _capture_spans(monkeypatch):
    spans = []

    @contextlib.contextmanager
    def fake_span(_name, **fields):
        spans.append(fields)
        yield fields

    monkeypatch.setattr(processing, "perf_span", fake_span)
    return spans


def test_perf_fields_set_when_there_are_no_workouts(monkeypatch):
    spans = _capture_spans(monkeypatch)
    processing._recalculate_tss_history("a1", FakeDb([]))
    assert spans[0]["incremental"] is False
    assert spans[0]["rows_read"] == 0
    assert spans[0]["rows_upserted"] == 0


def test_perf_rows_read_counts_the_attempt_before_a_fallback(monkeypatch):
    rng = random.Random(5)
    today = datetime.now(timezone.utc).date()
    db = FakeDb(_random_workouts(rng, today, 100))
    processing._recalculate_tss_history("a1", db)
    # Inserted just now before ``since``: the incremental attempt reads, then falls back.
    t = datetime(today.year, today.month, today.day, 12, tzinfo=timezone.utc) - timedelta(days=30)
    db.tables["workouts"].append(
        {"athlete_id": "a1", "started_at": t.isoformat(), "tss": 10.0, "sport": "run", "source": "manual",
         "duration_seconds": 600, "duplicate_of": None, "created_at": datetime.now(timezone.utc).isoformat()}
    )
    spans = _capture_spans(monkeypatch)
    db.rows_read = 0
    processing._recalculate_tss_history("a1", db, since=today - timedelta(days=3))
    assert spans[0]["incremental"] is False
    assert spans[0]["rows_read"] == db.rows_read - 1  # all but the athlete row


def test_full_rebuild_gives_up_on_a_busy_lock_after_the_short_wait(monkeypatch):
    redis = FakeRedis()
    _as_replicas(monkeypatch, redis)
    monkeypatch.setattr(processing, "_PMC_LOCK_WAIT_S", 0.05)  # the background wait stays 30 s
    seen = _spy_since(monkeypatch)
    redis.store["pmc_lock:a1"] = "other-replica"
    t = time.monotonic()
    processing.recalculate_tss_history("a1", object())
    assert time.monotonic() - t < 1
    assert seen == [None]


def test_request_caller_waits_behind_a_background_one_only_its_own_bound(monkeypatch):
    """A background run holding the in-process lock (polling Redis) doesn't stretch a
    full-rebuild caller's wait past _PMC_LOCK_WAIT_S."""
    import app.core.body_cache as body_cache

    monkeypatch.setattr(body_cache, "bump_body_cache_sync", lambda _a: None)
    monkeypatch.setattr(processing, "_PMC_LOCK_WAIT_S", 0.05)
    seen = _spy_since(monkeypatch)
    with processing._pmc_local_lock("a1"):  # held by another thread's rebuild
        t = time.monotonic()
        worker = threading.Thread(target=processing.recalculate_tss_history, args=("a1", object()))
        worker.start()
        worker.join(2)
        assert not worker.is_alive()
        assert time.monotonic() - t < 1
    assert seen == [None]
