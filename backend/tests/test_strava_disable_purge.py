"""Strava disabled by default, deauthorization / delete purges, and the coach/MCP source filter."""
from __future__ import annotations

import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.dependencies import get_admin_db, get_current_athlete, get_user_db
from app.main import app
from app.routers import sync as sync_router
from app.services import coach_workout_data, strava_purge
from app.services.data_sources import (
    exclude_strava_sourced,
    is_strava_sourced,
    scrub_strava_tool_result,
    touched_by_strava,
)

ATHLETE = "ath-1"
SUB_ID = 4242
WEBHOOK_URL = "/v1/sync/strava/webhook"


# --- a small in-memory stand-in for the supabase client ---------------------------


class _Query:
    def __init__(self, db: "_FakeDb", table: str):
        self.db, self.table = db, table
        self.op, self.payload = "select", None
        self.preds: list = []
        self._single = False
        self._limit: int | None = None
        self._order: str | None = None
        self._negate = False

    # filters
    def _add(self, pred):
        if self._negate:
            self._negate = False
            self.preds.append(lambda r, p=pred: not p(r))
        else:
            self.preds.append(pred)
        return self

    @property
    def not_(self):
        self._negate = True
        return self

    def eq(self, col, val):
        return self._add(lambda r: r.get(col) == val or (r.get(col) is not None and str(r.get(col)) == str(val)))

    def gt(self, col, val):
        return self._add(lambda r: str(r.get(col)) > str(val))

    def in_(self, col, vals):
        return self._add(lambda r: r.get(col) in vals)

    def is_(self, col, val):
        return self._add(lambda r: r.get(col) is None if val == "null" else r.get(col) is val)

    def or_(self, expr):
        # Only strava_purge's "any Strava trace" filter is used; evaluate it the same way.
        assert expr == strava_purge._TOUCHED_FILTER
        self.db.or_filters.append(expr)
        return self._add(touched_by_strava)

    def filter(self, col, op, val):
        assert col == "source_ids->strava" and op == "cs"
        wanted = json.loads(val)

        def pred(r):
            ids = (r.get("source_ids") or {}).get("strava")
            ids = ids if isinstance(ids, list) else ([ids] if ids is not None else [])
            return all(str(w) in [str(i) for i in ids] for w in wanted)

        return self._add(pred)

    # shaping
    def select(self, *_a, **_k):
        return self

    def order(self, col, **_k):
        self._order = col
        return self

    def limit(self, n):
        self._limit = n
        return self

    def maybe_single(self):
        self._single = True
        return self

    # writes
    def update(self, payload):
        self.op, self.payload = "update", payload
        return self

    def delete(self):
        self.op = "delete"
        return self

    def _rows(self):
        rows = [r for r in self.db.tables.setdefault(self.table, []) if all(p(r) for p in self.preds)]
        if self._order:
            rows.sort(key=lambda r: str(r.get(self._order)))
        if self._limit is not None:
            rows = rows[: self._limit]
        return rows

    def execute(self):
        rows = self._rows()
        self.db.log.append((self.table, self.op, copy.deepcopy(self.payload), [r.get("id") for r in rows]))
        if self.op == "update":
            if self.db.dry_guard:
                raise AssertionError(f"write during dry run: {self.table}")
            for r in rows:
                r.update(copy.deepcopy(self.payload))
            return SimpleNamespace(data=rows)
        if self.op == "delete":
            if self.db.dry_guard:
                raise AssertionError(f"write during dry run: {self.table}")
            ids = {id(r) for r in rows}
            self.db.tables[self.table] = [r for r in self.db.tables[self.table] if id(r) not in ids]
            if self.table == "workouts":  # ON DELETE CASCADE
                gone = {r.get("id") for r in rows}
                for child in ("activity_streams", "activity_laps"):
                    self.db.tables[child] = [
                        c for c in self.db.tables.get(child, []) if c.get("workout_id") not in gone
                    ]
            return SimpleNamespace(data=rows)
        if self._single:
            return SimpleNamespace(data=copy.deepcopy(rows[0])) if rows else None
        return SimpleNamespace(data=copy.deepcopy(rows))


class _Bucket:
    def __init__(self, db):
        self.db = db

    def remove(self, paths):
        if self.db.dry_guard:
            raise AssertionError("storage remove during dry run")
        self.db.removed.extend(paths)


class _Storage:
    def __init__(self, db):
        self.db = db

    def from_(self, bucket):
        assert bucket == "activity-streams"
        return _Bucket(self.db)


class _FakeDb:
    def __init__(self, tables: dict[str, list[dict]] | None = None, *, dry_guard: bool = False):
        self.tables = copy.deepcopy(tables or {})
        self.log: list = []
        self.removed: list[str] = []
        self.or_filters: list[str] = []
        self.dry_guard = dry_guard
        self.storage = _Storage(self)

    def table(self, name):
        return _Query(self, name)

    def ids(self, table):
        return sorted(r["id"] for r in self.tables.get(table, []))


STRAVA_LAP = {"resource_state": 2, "activity": {"id": 11}, "distance": 1000}
FIT_LAP = {"lap_index": 0, "distance": 1000}


def _fixture_tables() -> dict[str, list[dict]]:
    return {
        "workouts": [
            # Strava only.
            {
                "id": "w1", "athlete_id": ATHLETE, "source": "strava", "external_id": "11",
                "primary_source": "strava", "source_ids": {"strava": ["11"]},
                "strava_activity_id": 11, "strava_streams_fetched": True,
                "raw_strava_payload": {"name": "Morning Run"},
            },
            # Strava created it, Garmin merged in later.
            {
                "id": "w2", "athlete_id": ATHLETE, "source": "strava", "external_id": "22",
                "primary_source": "garmin", "source_ids": {"strava": ["22"], "garmin": "g-22"},
                "strava_activity_id": 22, "garmin_activity_id": 9022, "strava_streams_fetched": True,
                "raw_strava_payload": {"name": "Ride"}, "splits_metric": [{"split": 1}],
            },
            # WHOOP created it, Strava merged in (Strava wrote the streams).
            {
                "id": "w3", "athlete_id": ATHLETE, "source": "whoop", "external_id": "wh-3",
                "primary_source": "whoop", "source_ids": {"strava": ["33"], "whoop": "wh-3"},
                "strava_activity_id": 33, "strava_streams_fetched": True,
                "raw_strava_payload": {"name": "Tempo"}, "intervals": [{"x": 1}], "intervals_source": "laps",
            },
            # Garmin only — must not be touched.
            {
                "id": "w4", "athlete_id": ATHLETE, "source": "garmin", "external_id": "g-4",
                "primary_source": "garmin", "source_ids": {"garmin": "g-4"}, "garmin_activity_id": 9004,
            },
            # Garmin created it (and its stream), Strava merged in later.
            {
                "id": "w5", "athlete_id": ATHLETE, "source": "garmin", "external_id": "g-5",
                "primary_source": "garmin", "source_ids": {"garmin": "g-5", "strava": ["55"]},
                "garmin_activity_id": 9005, "strava_activity_id": 55, "strava_streams_fetched": True,
            },
            # Logged by hand, then Strava merged and outranked it (its metrics won).
            {
                "id": "w6", "athlete_id": ATHLETE, "source": "manual", "external_id": "m-6",
                "primary_source": "strava", "source_ids": {"manual": "m-6", "strava": ["66"]},
                "strava_activity_id": 66, "title": "Strava title", "distance_m": 10000.0,
                "avg_hr": 150, "tss": 70.0, "duration_seconds": 3600, "sport": "run",
            },
        ],
        "activity_streams": [
            {"id": "s1", "workout_id": "w1", "athlete_id": ATHLETE, "storage_path": f"{ATHLETE}/w1.json.gz"},
            {"id": "s2", "workout_id": "w2", "athlete_id": ATHLETE, "storage_path": f"{ATHLETE}/w2.json.gz"},
            {"id": "s3", "workout_id": "w3", "athlete_id": ATHLETE, "storage_path": f"{ATHLETE}/w3.json.gz"},
            {"id": "s4", "workout_id": "w4", "athlete_id": ATHLETE, "storage_path": f"{ATHLETE}/w4.json.gz"},
            {"id": "s5", "workout_id": "w5", "athlete_id": ATHLETE, "storage_path": f"{ATHLETE}/w5.json.gz"},
        ],
        "activity_laps": [
            {"id": "l1", "workout_id": "w1", "raw_lap": STRAVA_LAP},
            {"id": "l2s", "workout_id": "w2", "raw_lap": STRAVA_LAP},
            {"id": "l2g", "workout_id": "w2", "raw_lap": FIT_LAP},
            {"id": "l3", "workout_id": "w3", "raw_lap": STRAVA_LAP},
            {"id": "l4", "workout_id": "w4", "raw_lap": FIT_LAP},
        ],
        "oauth_tokens": [
            {"id": "t1", "athlete_id": ATHLETE, "provider": "strava", "external_user_id": "777"},
            {"id": "t2", "athlete_id": ATHLETE, "provider": "whoop", "external_user_id": "w"},
        ],
        "athletes": [{"id": ATHLETE, "strava_athlete_id": 777}],
    }


def _workout(db, wid):
    return next(r for r in db.tables["workouts"] if r["id"] == wid)


# --- source filter ---------------------------------------------------------------


def test_is_strava_sourced_only_for_strava_only_rows():
    rows = _fixture_tables()["workouts"]
    assert [is_strava_sourced(r) for r in rows] == [True, False, False, False, False, True]
    assert [r["id"] for r in exclude_strava_sourced(rows)] == ["w2", "w3", "w4", "w5"]
    # A plain manual workout is not Strava's.
    assert not is_strava_sourced({"source": "manual", "source_ids": {}})
    # A WHOOP row whose source_ids lacks its own key is still WHOOP's.
    assert not is_strava_sourced({"source": "whoop", "source_ids": {"strava": ["1"]}, "strava_activity_id": 1})


def test_scrub_strava_tool_result_drops_strava_workouts():
    result = {
        "count": 2,
        "workouts": [{"id": "a", "source": "strava"}, {"id": "b", "source": "garmin"}],
        "hardest_session": {"id": "a", "source": "strava"},
    }
    out = scrub_strava_tool_result(result)
    assert out["workouts"] == [{"id": "b", "source": "garmin"}]
    assert out["hardest_session"] == {"error": "workout_not_found"}
    assert scrub_strava_tool_result({"id": "a", "source": "strava"}) == {"error": "workout_not_found"}
    assert scrub_strava_tool_result({"zones": [1, 2]}) == {"zones": [1, 2]}


def test_coach_workout_queries_exclude_strava_only(monkeypatch):
    monkeypatch.setattr(coach_workout_data, "fetch_athlete_timezone_offset_min", lambda *_a: 0)
    db = _FakeDb(_fixture_tables())
    rows = coach_workout_data.query_workouts(db, ATHLETE, limit=25)
    assert sorted(r["id"] for r in rows) == ["w2", "w3", "w4", "w5"]
    assert coach_workout_data.fetch_workout_by_id(db, ATHLETE, "w1") is None
    assert coach_workout_data.fetch_workout_by_id(db, ATHLETE, "w2")["id"] == "w2"
    # The stream-window tool refuses a Strava-only workout before reading its streams.
    out = coach_workout_data.slice_stream_window(db, ATHLETE, "w1", start_offset_min=0, end_offset_min=5)
    assert out == {"error": "streams_unavailable", "workout_id": "w1"}
    assert not any(t == "activity_streams" for t, *_ in db.log)


# --- purge rules -----------------------------------------------------------------


def test_purge_deletes_strava_only_and_strips_merged_without_touching_garmin():
    db = _FakeDb(_fixture_tables())
    report = strava_purge.purge_strava_for_athlete(db, ATHLETE)

    assert db.ids("workouts") == ["w2", "w3", "w4", "w5", "w6"]
    w2, w3, w4 = (_workout(db, w) for w in ("w2", "w3", "w4"))
    # Strava created it, Garmin merged later: Strava columns cleared, re-homed to Garmin,
    # FIT lap kept. Garmin skips fetching when a stream exists, so the stream is Strava's.
    assert w2["strava_activity_id"] is None and w2["raw_strava_payload"] is None
    assert w2["strava_streams_fetched"] is False and w2["splits_metric"] is None
    assert w2["source_ids"] == {"garmin": "g-22"}
    assert (w2["source"], w2["external_id"], w2["primary_source"]) == ("garmin", "g-22", "garmin")
    # WHOOP + Strava: Strava wrote the streams, so they go.
    assert w3["source_ids"] == {"whoop": "wh-3"} and w3["intervals"] is None and w3["intervals_source"] is None
    assert (w3["source"], w3["primary_source"]) == ("whoop", "whoop")
    # Garmin created w5, so its stream is Garmin's (Strava reuses a stored stream).
    assert sorted(r["workout_id"] for r in db.tables["activity_streams"]) == ["w4", "w5"]
    assert _workout(db, "w5")["source_ids"] == {"garmin": "g-5"}
    assert sorted(r["id"] for r in db.tables["activity_laps"]) == ["l2g", "l4"]
    assert sorted(db.removed) == [f"{ATHLETE}/w{i}.json.gz" for i in (1, 2, 3)] + [f"{ATHLETE}/w6.json.gz"]
    # Manual + Strava where Strava's metrics won: they're cleared, timing stays.
    w6 = _workout(db, "w6")
    assert (w6["title"], w6["distance_m"], w6["avg_hr"], w6["tss"]) == (None, None, None, None)
    assert (w6["duration_seconds"], w6["sport"], w6["primary_source"]) == (3600, "run", "manual")
    assert w6["source_ids"] == {"manual": "m-6"}
    # Garmin-only row untouched.
    assert w4 == _fixture_tables()["workouts"][3]
    # Tokens and link.
    assert [t["provider"] for t in db.tables["oauth_tokens"]] == ["whoop"]
    assert db.tables["athletes"][0]["strava_athlete_id"] is None
    assert report.as_dict() == {
        "workouts_deleted": 1, "workouts_stripped": 4, "streams_deleted": 3,
        "ambiguous_streams_kept": 1, "laps_deleted": 2, "tokens_deleted": 1, "athletes": 1,
    }


def test_purge_ambiguous_streams_flag_deletes_garmin_merged_streams():
    db = _FakeDb(_fixture_tables())
    strava_purge.purge_strava_workouts(db, athlete_id=ATHLETE, purge_ambiguous_streams=True)
    assert [r["workout_id"] for r in db.tables["activity_streams"]] == ["w4"]  # w5's too


def test_purge_dry_run_changes_nothing():
    db = _FakeDb(_fixture_tables(), dry_guard=True)
    report = strava_purge.purge_strava_for_athlete(db, ATHLETE, dry_run=True)
    assert db.tables == _fixture_tables()
    assert report.workouts_deleted == 1 and report.workouts_stripped == 4 and report.tokens_deleted == 1


def test_delete_strava_activity_deletes_strava_only_workout_and_streams():
    db = _FakeDb(_fixture_tables())
    report = strava_purge.delete_strava_activity(db, ATHLETE, 11)
    assert db.ids("workouts") == ["w2", "w3", "w4", "w5", "w6"]
    assert "w1" not in [r["workout_id"] for r in db.tables["activity_streams"]]
    assert "l1" not in [r["id"] for r in db.tables["activity_laps"]]
    assert db.removed == [f"{ATHLETE}/w1.json.gz"]
    assert report.workouts_deleted == 1 and report.workouts_stripped == 0


def test_delete_strava_activity_on_merged_workout_strips_only_strava():
    db = _FakeDb(_fixture_tables())
    strava_purge.delete_strava_activity(db, ATHLETE, 33)
    w3 = _workout(db, "w3")
    assert w3["strava_activity_id"] is None and w3["source_ids"] == {"whoop": "wh-3"}
    assert db.ids("workouts") == ["w1", "w2", "w3", "w4", "w5", "w6"]


def test_delete_strava_activity_finds_duplicate_merged_by_source_ids():
    tables = _fixture_tables()
    tables["workouts"][1]["source_ids"]["strava"] = ["22", "23"]
    db = _FakeDb(tables)
    strava_purge.delete_strava_activity(db, ATHLETE, 23)
    w2 = _workout(db, "w2")
    # Only the duplicate's id goes; the primary Strava detail (22) is a different activity.
    assert w2["source_ids"]["strava"] == ["22"] and w2["strava_activity_id"] == 22


def test_delete_strava_activity_is_scoped_to_the_athlete():
    tables = _fixture_tables()
    for r in tables["workouts"]:
        r["athlete_id"] = "someone-else"
    db = _FakeDb(tables)
    strava_purge.delete_strava_activity(db, ATHLETE, 11)
    assert db.ids("workouts") == ["w1", "w2", "w3", "w4", "w5", "w6"]


def test_delete_strava_activity_keeps_a_row_another_strava_recording_shares():
    tables = _fixture_tables()
    tables["workouts"][0]["source_ids"]["strava"] = ["11", "12"]
    db = _FakeDb(tables)
    strava_purge.delete_strava_activity(db, ATHLETE, 11)
    w1 = _workout(db, "w1")
    # Activity 12 still exists in Strava: the row stays, 11's detail, stream and laps go.
    assert w1["source_ids"] == {"strava": ["12"]} and w1["strava_activity_id"] is None
    assert w1["raw_strava_payload"] is None
    assert "w1" not in [r["workout_id"] for r in db.tables["activity_streams"]]
    assert "l1" not in [r["id"] for r in db.tables["activity_laps"]]


def test_purge_failure_leaves_the_link_for_a_retry(monkeypatch):
    db = _FakeDb(_fixture_tables())
    monkeypatch.setattr(strava_purge, "_delete_stream", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("storage")))
    with pytest.raises(RuntimeError):
        strava_purge.purge_strava_for_athlete(db, ATHLETE)
    assert "strava" in [t["provider"] for t in db.tables["oauth_tokens"]]
    assert db.tables["athletes"][0]["strava_athlete_id"] == 777


# --- routes and webhook ----------------------------------------------------------


@pytest.fixture(autouse=True)
def _cleanup(monkeypatch):
    monkeypatch.setattr(settings, "STRAVA_WEBHOOK_SUBSCRIPTION_ID", SUB_ID)
    monkeypatch.setattr(settings, "STRAVA_WEBHOOK_PATH_SECRET", "")
    monkeypatch.setattr(sync_router, "_strava_event_is_duplicate", AsyncMock(return_value=False))
    yield
    app.dependency_overrides = {}


def test_strava_is_disabled_by_default():
    from app.config import Settings

    assert Settings.model_fields["STRAVA_ENABLED"].default is False
    assert settings.STRAVA_ENABLED is False


@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "/v1/sync/oauth/strava/authorize"),
        ("get", "/v1/sync/oauth/strava/callback?code=x&state=y"),
        ("post", "/v1/sync/strava/backfill"),
        ("post", "/v1/activities/w1/refetch-strava"),
        ("post", "/v1/activities/w1/hydrate-streams"),
    ],
)
def test_strava_routes_404_while_disabled(method, path):
    db = _FakeDb(_fixture_tables())
    app.dependency_overrides[get_current_athlete] = lambda: ATHLETE
    app.dependency_overrides[get_admin_db] = lambda: db
    app.dependency_overrides[get_user_db] = lambda: db
    with TestClient(app) as client:
        res = getattr(client, method)(path)
    assert res.status_code == 404
    assert "Strava isn't available" in res.json()["detail"]


def test_oauth_complete_for_strava_404s_while_disabled():
    app.dependency_overrides[get_current_athlete] = lambda: ATHLETE
    app.dependency_overrides[get_admin_db] = lambda: _FakeDb()
    with patch.object(sync_router, "take_pending_link", AsyncMock()) as take:
        with TestClient(app) as client:
            res = client.post("/v1/sync/oauth/strava/complete", json={"result": "x" * 16})
    assert res.status_code == 404
    take.assert_not_awaited()


def test_sync_status_reports_strava_unavailable():
    db = _FakeDb(_fixture_tables())
    app.dependency_overrides[get_current_athlete] = lambda: ATHLETE
    app.dependency_overrides[get_user_db] = lambda: db
    with TestClient(app) as client:
        res = client.get("/v1/sync/status")
    assert res.json()["integrations"]["strava"] == {"connected": True, "available": False, "last_sync": None}


def test_startup_backfill_skipped_while_disabled(monkeypatch):
    import app.main as main_mod

    monkeypatch.setattr(settings, "BACKGROUND_LOOPS_ENABLED", True)
    monkeypatch.setattr(settings, "STRAVA_STARTUP_BACKFILL_ENABLED", True)
    spawned = []
    monkeypatch.setattr(main_mod, "_spawn", lambda coro, **_k: spawned.append(coro))
    import asyncio

    asyncio.run(main_mod.start_strava_startup_backfill())
    assert spawned == []


def _post(db, payload):
    app.dependency_overrides[get_admin_db] = lambda: db
    with TestClient(app) as client:
        return client.post(WEBHOOK_URL, json={"subscription_id": SUB_ID, **payload})


def test_webhook_create_ignored_while_disabled():
    db = _FakeDb(_fixture_tables())
    with patch("app.services.strava.ingest_strava_activity", AsyncMock()) as ingest:
        res = _post(db, {"aspect_type": "create", "object_type": "activity", "object_id": 55, "owner_id": 777})
    assert res.status_code == 200
    ingest.assert_not_awaited()
    assert db.log == []


def test_webhook_create_ingests_when_enabled(monkeypatch):
    monkeypatch.setattr(settings, "STRAVA_ENABLED", True)
    db = _FakeDb(_fixture_tables())
    with patch("app.services.strava.ingest_strava_activity", AsyncMock()) as ingest:
        res = _post(db, {"aspect_type": "create", "object_type": "activity", "object_id": 55, "owner_id": 777})
    assert res.status_code == 200
    ingest.assert_awaited_once()


def test_webhook_deauthorization_deletes_tokens_and_strava_data():
    db = _FakeDb(_fixture_tables())
    with patch.object(sync_router, "invalidate_athlete_caches", AsyncMock()), patch.object(
        strava_purge, "recompute_after_purge"
    ) as recompute:
        res = _post(
            db,
            {"aspect_type": "update", "object_type": "athlete", "object_id": 777, "owner_id": 777,
             "updates": {"authorized": "false"}},
        )
    assert res.status_code == 200
    assert [t["provider"] for t in db.tables["oauth_tokens"]] == ["whoop"]
    assert db.ids("workouts") == ["w2", "w3", "w4", "w5", "w6"]
    assert _workout(db, "w2")["raw_strava_payload"] is None
    assert db.tables["athletes"][0]["strava_athlete_id"] is None
    recompute.assert_called_once_with(db, ATHLETE)


def test_webhook_deauthorization_falls_back_to_athlete_link():
    tables = _fixture_tables()
    tables["oauth_tokens"] = []  # token already gone
    db = _FakeDb(tables)
    with patch.object(sync_router, "invalidate_athlete_caches", AsyncMock()), patch.object(
        strava_purge, "recompute_after_purge"
    ):
        _post(
            db,
            {"aspect_type": "update", "object_type": "athlete", "object_id": 777, "owner_id": 777,
             "updates": {"authorized": "false"}},
        )
    assert db.ids("workouts") == ["w2", "w3", "w4", "w5", "w6"]


def test_webhook_athlete_update_without_deauth_is_ignored():
    db = _FakeDb(_fixture_tables())
    _post(db, {"aspect_type": "update", "object_type": "athlete", "object_id": 777, "owner_id": 777,
               "updates": {"title": "x"}})
    assert db.ids("workouts") == ["w1", "w2", "w3", "w4", "w5", "w6"]


def test_webhook_activity_delete_deletes_workout_even_while_disabled():
    db = _FakeDb(_fixture_tables())
    with patch.object(sync_router, "invalidate_athlete_caches", AsyncMock()), patch.object(
        strava_purge, "recompute_after_purge"
    ):
        res = _post(db, {"aspect_type": "delete", "object_type": "activity", "object_id": 11, "owner_id": 777})
    assert res.status_code == 200
    assert db.ids("workouts") == ["w2", "w3", "w4", "w5", "w6"]
    assert db.removed == [f"{ATHLETE}/w1.json.gz"]


def test_unlink_strava_purges_strava_data():
    db = _FakeDb(_fixture_tables())
    app.dependency_overrides[get_current_athlete] = lambda: ATHLETE
    app.dependency_overrides[get_admin_db] = lambda: db
    with patch.object(sync_router, "_deauthorize_strava", AsyncMock(return_value=True)), patch.object(
        sync_router, "invalidate_athlete_caches", AsyncMock()
    ), patch.object(strava_purge, "recompute_after_purge"):
        with TestClient(app) as client:
            res = client.delete("/v1/sync/strava")
    assert res.status_code == 200 and res.json()["connected"] is False
    assert db.ids("workouts") == ["w2", "w3", "w4", "w5", "w6"]
    assert [t["provider"] for t in db.tables["oauth_tokens"]] == ["whoop"]


def test_unlink_strava_500s_when_purge_fails():
    db = _FakeDb(_fixture_tables())
    app.dependency_overrides[get_current_athlete] = lambda: ATHLETE
    app.dependency_overrides[get_admin_db] = lambda: db
    with patch.object(sync_router, "_deauthorize_strava", AsyncMock(return_value=True)), patch.object(
        strava_purge, "purge_strava_for_athlete", side_effect=RuntimeError("db down")
    ):
        with TestClient(app) as client:
            res = client.delete("/v1/sync/strava")
    assert res.status_code == 500
    # Still linked, so the app keeps offering Unlink and the purge can be retried.
    assert "strava" in [t["provider"] for t in db.tables["oauth_tokens"]]


# --- one-time purge script -------------------------------------------------------


def _load_script():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "scripts" / "purge_strava_data.py"
    spec = importlib.util.spec_from_file_location("purge_strava_data", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_script_dry_run_counts_without_writing():
    mod = _load_script()
    db = _FakeDb(_fixture_tables(), dry_guard=True)
    report = mod.run(db, dry_run=True)
    assert db.tables == _fixture_tables()
    assert (report.workouts_deleted, report.workouts_stripped, report.tokens_deleted) == (1, 4, 1)


def test_script_apply_purges_everyone(monkeypatch):
    mod = _load_script()
    tables = _fixture_tables()
    # A second athlete who unlinked long ago: no token, no link, but a Strava-only workout.
    tables["workouts"].append(
        {"id": "w9", "athlete_id": "ath-2", "source": "strava", "external_id": "99",
         "primary_source": "strava", "source_ids": {"strava": ["99"]}, "strava_activity_id": 99}
    )
    db = _FakeDb(tables)
    with patch.object(strava_purge, "recompute_after_purge") as recompute:
        report = mod.run(db, dry_run=False, deauthorize=False)
    assert db.ids("workouts") == ["w2", "w3", "w4", "w5", "w6"]
    assert report.workouts_deleted == 2
    assert sorted(c.args[1] for c in recompute.call_args_list) == [ATHLETE, "ath-2"]
