"""Daily biometrics writes are safe across API replicas: one merge per (athlete, day) at a
time (Redis lock), and the write itself is a field-level merge (merge_biometrics_day), so
two pushes for the same day can't wipe each other's fields."""
from __future__ import annotations

import threading
import time
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.services import processing
from tests.test_process_and_save_biometrics import _BioDb, _default_responses, _payload


class _RpcDb:
    """Records rpc calls and (fallback) upserts."""

    def __init__(self, rpc_result=None, rpc_error=None):
        self.rpc_calls: list[tuple[str, dict]] = []
        self.upserts: list[dict] = []
        self._result, self._error = rpc_result, rpc_error

    def rpc(self, name, params):
        self.rpc_calls.append((name, params))

        def execute():
            if self._error:
                raise self._error
            return SimpleNamespace(data=self._result)

        return SimpleNamespace(execute=execute)

    def table(self, name):
        db = self

        class _T:
            def upsert(self, payload, **_k):
                db.upserts.append(payload)
                return SimpleNamespace(execute=lambda: SimpleNamespace(data=[]))

        return _T()


def test_biometrics_write_goes_through_the_field_level_merge():
    db = _RpcDb(rpc_result=True)
    processing._upsert_biometrics_sync(db, {"athlete_id": "a", "date": date(2026, 5, 20), "hrv_rmssd": 61.0})
    assert db.rpc_calls == [("merge_biometrics_day", {"p_row": {"athlete_id": "a", "date": "2026-05-20", "hrv_rmssd": 61.0}})]
    assert db.upserts == []  # no whole-row overwrite


@pytest.mark.parametrize("db", [
    _RpcDb(rpc_error=RuntimeError("{'code': 'PGRST202', 'message': 'Could not find the function public.merge_biometrics_day'}")),
    _RpcDb(rpc_result=MagicMock()),  # not the function's `true`: nothing was written
])
def test_biometrics_write_falls_back_to_the_upsert_before_the_migration(db):
    processing._upsert_biometrics_sync(db, {"athlete_id": "a", "date": "2026-05-20", "resting_hr": 48})
    assert db.upserts == [{"athlete_id": "a", "date": "2026-05-20", "resting_hr": 48}]


def test_biometrics_write_error_from_the_merge_is_raised():
    db = _RpcDb(rpc_error=RuntimeError("value out of range"))
    with pytest.raises(RuntimeError):
        processing._upsert_biometrics_sync(db, {"athlete_id": "a", "date": "2026-05-20"})
    assert db.upserts == []


def test_official_garmin_marker_is_written_with_the_values():
    db = _BioDb(_default_responses())
    processing.process_and_save_biometrics(_payload(source="garmin", hrv_rmssd=60.0), "ath-1", db,
                                           skip_pmc_recalc=True, via_garmin_api=True)
    assert db.upserts["biometrics"][0]["via_garmin_api"] is True
    db = _BioDb(_default_responses())
    processing.process_and_save_biometrics(_payload(), "ath-1", db, skip_pmc_recalc=True)
    assert "via_garmin_api" not in db.upserts["biometrics"][0]  # never cleared by a save


class _SharedRedis:
    """One Redis shared by every "replica" (SET NX PX / compare-and-delete)."""

    def __init__(self):
        self.store: dict[str, str] = {}
        self.guard = threading.Lock()

    def set(self, key, value, nx=False, px=None):
        with self.guard:
            if nx and key in self.store:
                return None
            self.store[key] = value
            return True

    def eval(self, _script, _n, key, token):
        with self.guard:
            if self.store.get(key) == token:
                del self.store[key]
                return 1
            return 0


def test_day_is_serialized_with_another_replica_holding_it():
    """Another replica holds the day: this one waits for it (instead of both reading the
    empty day and the last write dropping the other's fields)."""
    redis = _SharedRedis()
    redis.store["bio_lock:ath-1:2026-05-20"] = "other-replica"
    released_at: list[float] = []

    def other_replica_finishes():
        time.sleep(0.3)
        released_at.append(time.monotonic())
        redis.eval(None, 1, "bio_lock:ath-1:2026-05-20", "other-replica")

    started: list[float] = []

    def merge(payload, athlete_id, db, **kw):
        started.append(time.monotonic())
        assert redis.store.get("bio_lock:ath-1:2026-05-20")  # held by this replica now
        return {}

    t = threading.Thread(target=other_replica_finishes)
    with patch("app.core.redis.get_sync_redis", lambda: redis), \
            patch.object(processing, "_process_and_save_biometrics", merge), \
            patch("app.core.body_cache.bump_body_cache_sync", lambda *_a: None):
        t.start()
        processing.process_and_save_biometrics(_payload(), "ath-1", MagicMock())
        t.join()
    assert started and released_at and started[0] >= released_at[0]
    assert redis.store == {}  # released after the write


def test_concurrent_saves_of_one_day_never_overlap():
    redis = _SharedRedis()
    active = []
    overlaps = []

    def merge(payload, athlete_id, db, **kw):
        active.append(1)
        if len(active) > 1:
            overlaps.append(True)
        time.sleep(0.05)
        active.pop()
        return {}

    with patch("app.core.redis.get_sync_redis", lambda: redis), \
            patch.object(processing, "_process_and_save_biometrics", merge), \
            patch("app.core.body_cache.bump_body_cache_sync", lambda *_a: None):
        threads = [
            threading.Thread(target=processing.process_and_save_biometrics, args=(_payload(), "ath-1", MagicMock()))
            for _ in range(4)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert overlaps == []
    assert processing._BIO_LOCKS == {}  # the registry doesn't grow


def test_redis_failure_still_saves_the_day():
    class Down:
        def set(self, *a, **k):
            raise ConnectionError("redis down")

    calls = []
    with patch("app.core.redis.get_sync_redis", lambda: Down()), \
            patch.object(processing, "_process_and_save_biometrics", lambda *a, **k: calls.append(1) or {}), \
            patch("app.core.body_cache.bump_body_cache_sync", lambda *_a: None):
        processing.process_and_save_biometrics(_payload(), "ath-1", MagicMock())
    assert calls == [1]  # unlocked, protected by the field-level merge


def test_held_past_the_wait_goes_ahead(monkeypatch):
    redis = _SharedRedis()
    redis.store["bio_lock:ath-1:2026-05-20"] = "stuck-replica"
    monkeypatch.setattr(processing, "_BIO_LOCK_WAIT_S", 0.1)
    calls = []
    with patch("app.core.redis.get_sync_redis", lambda: redis), \
            patch.object(processing, "_process_and_save_biometrics", lambda *a, **k: calls.append(1) or {}), \
            patch("app.core.body_cache.bump_body_cache_sync", lambda *_a: None):
        processing.process_and_save_biometrics(_payload(), "ath-1", MagicMock())
    assert calls == [1]
    assert redis.store == {"bio_lock:ath-1:2026-05-20": "stuck-replica"}  # not ours to release


# ---------------------------------------------------------------------------
# Full-row vs partial writers (what merge_biometrics_day may clear)


def test_partial_writer_never_sends_nulls():
    # A partial writer (day strain, weigh-in, body metrics) owns only its fields: a None
    # must not reach the merge, where an explicit null clears the column.
    db = _RpcDb(rpc_result=True)
    processing._upsert_biometrics_sync(
        db, {"athlete_id": "a", "date": "2026-05-20", "strain_score": 12, "strain_load_cv": None}
    )
    assert db.rpc_calls == [("merge_biometrics_day", {"p_row": {"athlete_id": "a", "date": "2026-05-20", "strain_score": 12}})]


def test_full_recompute_sends_explicit_nulls_to_clear():
    db = _RpcDb(rpc_result=True)
    processing._upsert_biometrics_sync(db, {"athlete_id": "a", "date": "2026-05-20", "hrv_rmssd": None}, clears=True)
    assert db.rpc_calls[0][1]["p_row"] == {"athlete_id": "a", "date": "2026-05-20", "hrv_rmssd": None}


def test_full_row_write_clears_only_what_was_stored():
    row = {"athlete_id": "a", "date": "2026-05-20", "hrv_rmssd": None, "weight_kg": None, "resting_hr": 48}
    existing = {"hrv_rmssd": 61.0, "weight_kg": None}
    # hrv_rmssd: stored, now empty -> explicit null (cleared). weight_kg: empty when read ->
    # left out, so a weigh-in that landed meanwhile (no day lock) is kept by the merge.
    assert processing._full_row_write(row, existing) == {
        "athlete_id": "a", "date": "2026-05-20", "hrv_rmssd": None, "resting_hr": 48,
    }


def test_full_recompute_write_leaves_out_fields_empty_in_both():
    db = _BioDb(_default_responses())  # no stored row
    processing.process_and_save_biometrics(_payload(hrv_rmssd=60.0), "ath-1", db, skip_pmc_recalc=True)
    written = db.upserts["biometrics"][0]
    assert written["hrv_rmssd"] == 60.0
    assert not [k for k, v in written.items() if v is None]  # nothing to clear on a new day
    assert "weight_kg" not in written


def test_full_recompute_clears_a_stored_value_it_no_longer_has():
    stored = {"athlete_id": "ath-1", "date": "2026-05-20", "sleep_score": 80, "metric_sources": {"sleep_score": "astraphe"}}
    responses = _default_responses()
    responses["biometrics"] = [SimpleNamespace(data=None), SimpleNamespace(data=[]), SimpleNamespace(data=stored)]
    db = _BioDb(responses)
    with patch.object(processing, "_compute_sleep_score_without_architecture", lambda *a, **k: None), \
            patch.object(processing, "compute_sleep_score", lambda *a, **k: None):
        processing.process_and_save_biometrics(
            _payload(sleep_duration_min=420), "ath-1", db, skip_pmc_recalc=True
        )
    written = db.upserts["biometrics"][0]
    assert "sleep_score" in written and written["sleep_score"] is None
