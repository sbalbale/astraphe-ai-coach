"""app.services.retention: the daily retention pass (U22)."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.config import settings
from app.services import retention

NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _fresh_day(monkeypatch):
    monkeypatch.setattr(retention, "_last_day", None)


class _Query:
    def __init__(self, db, table):
        self.db, self.table, self.filters, self.op = db, table, [], None

    def delete(self):
        self.op = "delete"
        return self

    @property
    def not_(self):
        self.filters.append("not")
        return self

    def is_(self, col, val):
        self.filters.append(("is", col, val))
        return self

    def lt(self, col, val):
        self.filters.append(("lt", col, val))
        return self

    def execute(self):
        self.db.calls.append((self.table, self.op, tuple(self.filters)))
        return SimpleNamespace(data=self.db.results.pop(0) if self.db.results else [])


class _Rpc:
    def __init__(self, db, name, params):
        self.db, self.name, self.params = db, name, params

    def execute(self):
        self.db.rpcs.append((self.name, self.params))
        value = self.db.rpc_results[self.name]
        if isinstance(value, Exception):
            raise value
        if isinstance(value, list):
            value = value.pop(0)
        return SimpleNamespace(data=value)


class _Db:
    def __init__(self, results=None, rpc_results=None):
        self.results = list(results or [])
        self.rpc_results = rpc_results or {}
        self.calls: list = []
        self.rpcs: list = []

    def table(self, name):
        return _Query(self, name)

    def rpc(self, name, params):
        return _Rpc(self, name, params)


def test_prune_push_tokens_deletes_gone_and_stale_tokens():
    db = _Db(results=[[{"id": 1}, {"id": 2}], [{"id": 3}]])
    assert retention.prune_push_tokens(db, NOW, stale_days=270) == 3
    gone, stale = db.calls
    assert gone == ("push_tokens", "delete", ("not", ("is", "invalid_at", "null")))
    assert stale[0:2] == ("push_tokens", "delete")
    (_, col, cutoff), = stale[2]
    assert col == "updated_at"
    assert cutoff == "2026-04-05T12:00:00+00:00"  # 270 days before NOW


def test_prune_push_tokens_stale_disabled_with_zero():
    db = _Db(results=[[]])
    assert retention.prune_push_tokens(db, NOW, stale_days=0) == 0
    assert len(db.calls) == 1


def test_strip_walks_each_table_with_the_returned_cursor():
    db = _Db(rpc_results={"retention_strip_raw_payload_locations": [
        {"scanned": 2000, "changed": 5, "last_id": "w-1"},
        {"scanned": 3, "changed": 2, "last_id": None},
        {"scanned": 0, "changed": 0, "last_id": None},
    ]})
    assert retention.strip_raw_payload_locations(db) == 7
    assert [p for _, p in db.rpcs] == [
        {"p_table": "workouts", "p_after": None, "p_limit": retention.STRIP_BATCH},
        {"p_table": "workouts", "p_after": "w-1", "p_limit": retention.STRIP_BATCH},
        {"p_table": "activity_laps", "p_after": None, "p_limit": retention.STRIP_BATCH},
    ]


def test_strip_stops_at_the_daily_cap_per_table():
    full = {"scanned": 2000, "changed": 0, "last_id": "x"}
    db = _Db(rpc_results={"retention_strip_raw_payload_locations": [full] * 100})
    retention.strip_raw_payload_locations(db)
    assert len(db.rpcs) == 2 * retention.STRIP_MAX_BATCHES


def test_run_retention_runs_every_step_even_when_one_fails(monkeypatch):
    monkeypatch.setattr(settings, "RETENTION_AUTH_AUDIT_DAYS", 90)
    monkeypatch.setattr(settings, "RETENTION_PUSH_TOKEN_STALE_DAYS", 270)
    db = _Db(
        results=[[{"id": 1}], []],
        rpc_results={
            "retention_prune_auth_audit_log": RuntimeError("permission denied for table audit_log_entries"),
            "retention_strip_raw_payload_locations": [
                {"scanned": 4, "changed": 4, "last_id": None},
                {"scanned": 0, "changed": 0, "last_id": None},
            ],
        },
    )
    monkeypatch.setattr(retention, "prune_account_exports", lambda _db, _now: 2)
    out = retention.run_retention(db, NOW)
    assert out == {"push_tokens": 1, "auth_audit_log": None, "raw_payload_locations": 4, "account_exports": 2}
    assert ("retention_prune_auth_audit_log", {"p_days": 90}) in db.rpcs


def test_run_daily_runs_once_per_day_with_redis():
    store: dict = {}

    class _Redis:
        def set(self, key, val, nx=False, ex=None):
            if nx and key in store:
                return None
            store[key] = val
            return True

        def delete(self, key):
            store.pop(key, None)

    with patch("app.core.redis.get_sync_redis", return_value=_Redis()), patch(
        "app.dependencies.get_admin_db", return_value=MagicMock()
    ), patch.object(retention, "run_retention", return_value={}) as run:
        assert retention.run_daily(NOW) is True
        assert retention.run_daily(NOW) is False
        # Another replica (fresh process state) sees today's claim and skips.
        retention._last_day = None
        assert retention.run_daily(NOW) is False
        assert retention.run_daily(datetime(2027, 1, 1, 0, 5, tzinfo=timezone.utc)) is True
    assert run.call_count == 2


def test_run_daily_releases_the_day_when_the_pass_crashes():
    store: dict = {}

    class _Redis:
        def set(self, key, val, nx=False, ex=None):
            if nx and key in store:
                return None
            store[key] = val
            return True

        def delete(self, key):
            store.pop(key, None)

    with patch("app.core.redis.get_sync_redis", return_value=_Redis()), patch(
        "app.dependencies.get_admin_db", side_effect=RuntimeError("no service key")
    ):
        with pytest.raises(RuntimeError):
            retention.run_daily(NOW)
    assert store == {}


def test_run_daily_without_redis_runs_once_per_day_per_process():
    with patch("app.core.redis.get_sync_redis", return_value=None), patch(
        "app.dependencies.get_admin_db", return_value=MagicMock()
    ), patch.object(retention, "run_retention", return_value={}) as run:
        assert retention.run_daily(NOW) is True
        assert retention.run_daily(NOW) is False  # the next hourly check
        assert retention.run_daily(datetime(2027, 1, 1, 0, 5, tzinfo=timezone.utc)) is True
    assert run.call_count == 2
