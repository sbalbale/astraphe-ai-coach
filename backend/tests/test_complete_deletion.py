"""U6: complete deletion and unlink.

WHOOP / Intervals.icu data purge on unlink, WHOOP grant revocation with retry, the
provider deregistration hooks, the Resend contact on deletion / email change, and the
account_cleanup_jobs retry queue.
"""
from __future__ import annotations

import asyncio
import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.dependencies import get_admin_db, get_current_athlete, get_recently_authenticated_user, get_user_db
from app.main import app
from app.services import account_deletion, cleanup_queue, provider_purge, resend_service

ATHLETE = "ath-1"
USER = "user-1"


# --- in-memory supabase stand-in --------------------------------------------------------------


class _Query:
    def __init__(self, db: "_FakeDb", table: str):
        self.db, self.table = db, table
        self.op, self.payload = "select", None
        self.preds: list = []
        self._single = False
        self._limit: int | None = None
        self._range: tuple[int, int] | None = None
        self._order: str | None = None

    def _add(self, pred):
        self.preds.append(pred)
        return self

    def eq(self, col, val):
        return self._add(lambda r: r.get(col) == val)

    def gt(self, col, val):
        return self._add(lambda r: str(r.get(col)) > str(val))

    def in_(self, col, vals):
        return self._add(lambda r: r.get(col) in vals)

    def or_(self, expr):
        # Only provider_purge's "touched by P" filter.
        parts = expr.split(",")
        prov = parts[0].split(".eq.")[1]
        assert expr == f"source.eq.{prov},primary_source.eq.{prov},source_ids->{prov}.not.is.null"
        return self._add(
            lambda r: r.get("source") == prov
            or r.get("primary_source") == prov
            or (r.get("source_ids") or {}).get(prov) is not None
        )

    def select(self, *_a, **_k):
        return self

    def order(self, col, **_k):
        self._order = col
        return self

    def limit(self, n):
        self._limit = n
        return self

    def range(self, a, b):
        self._range = (a, b)
        return self

    def maybe_single(self):
        self._single = True
        return self

    def insert(self, payload):
        self.op, self.payload = "insert", payload
        return self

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
        if self._range is not None:
            rows = rows[self._range[0] : self._range[1] + 1]
        if self._limit is not None:
            rows = rows[: self._limit]
        return rows

    def execute(self):
        if self.table in self.db.fail_tables:
            raise RuntimeError(f"{self.table} down")
        if self.op == "insert":
            row = {"id": f"job-{len(self.db.tables.setdefault(self.table, [])) + 1}", "attempts": 0, **copy.deepcopy(self.payload)}
            self.db.tables[self.table].append(row)
            self.db.log.append((self.table, "insert", copy.deepcopy(self.payload)))
            return SimpleNamespace(data=[row])
        rows = self._rows()
        self.db.log.append((self.table, self.op, copy.deepcopy(self.payload)))
        if self.op == "update":
            for r in rows:
                r.update(copy.deepcopy(self.payload))
            return SimpleNamespace(data=rows)
        if self.op == "delete":
            ids = {id(r) for r in rows}
            self.db.tables[self.table] = [r for r in self.db.tables[self.table] if id(r) not in ids]
            if self.table == "workouts":
                gone = {r.get("id") for r in rows}
                self.db.tables["activity_streams"] = [
                    c for c in self.db.tables.get("activity_streams", []) if c.get("workout_id") not in gone
                ]
            return SimpleNamespace(data=rows)
        if self._single:
            return SimpleNamespace(data=copy.deepcopy(rows[0])) if rows else None
        return SimpleNamespace(data=copy.deepcopy(rows))


class _Bucket:
    def __init__(self, db, name):
        self.db, self.name = db, name

    def remove(self, paths):
        if self.name in self.db.fail_buckets:
            raise RuntimeError("storage down")
        self.db.removed.extend(paths)

    def list(self, path, options=None):
        if self.name in self.db.fail_buckets:
            raise RuntimeError("storage down")
        return []


class _FakeDb:
    def __init__(self, tables=None):
        self.tables = copy.deepcopy(tables or {})
        self.log: list = []
        self.removed: list[str] = []
        self.fail_tables: set[str] = set()
        self.fail_buckets: set[str] = set()
        self.storage = SimpleNamespace(from_=lambda name: _Bucket(self, name))
        self.claimed: list = []

    def table(self, name):
        return _Query(self, name)

    def rpc(self, name, params):
        assert name == cleanup_queue.CLAIM_RPC

        def _exec():
            jobs = self.tables.get(cleanup_queue.TABLE, [])
            for j in jobs:
                j["attempts"] = j.get("attempts", 0) + 1
            self.claimed.append(params)
            return SimpleNamespace(data=copy.deepcopy(jobs))

        return SimpleNamespace(execute=_exec)

    def ids(self, table):
        return sorted(r["id"] for r in self.tables.get(table, []))

    def row(self, table, rid):
        return next(r for r in self.tables[table] if r["id"] == rid)


# --- provider purge ---------------------------------------------------------------------------


def _purge_tables():
    return {
        "workouts": [
            # WHOOP only.
            {"id": "w1", "athlete_id": ATHLETE, "source": "whoop", "external_id": "wh-1",
             "primary_source": "whoop", "source_ids": {"whoop": "wh-1"}, "title": "Run", "tss": 50},
            # Garmin created it, WHOOP merged in (Garmin outranks WHOOP).
            {"id": "w2", "athlete_id": ATHLETE, "source": "garmin", "external_id": "g-2",
             "primary_source": "garmin", "source_ids": {"garmin": "g-2", "whoop": "wh-2"},
             "garmin_activity_id": 2, "title": "Ride", "tss": 80},
            # WHOOP created it, HealthKit merged in (WHOOP outranks HealthKit).
            {"id": "w3", "athlete_id": ATHLETE, "source": "whoop", "external_id": "wh-3",
             "primary_source": "whoop", "source_ids": {"whoop": "wh-3", "healthkit": "hk-3"},
             "title": "Lift", "tss": 30, "avg_hr": 120},
            # Someone else's WHOOP workout.
            {"id": "w9", "athlete_id": "other", "source": "whoop", "external_id": "wh-9",
             "primary_source": "whoop", "source_ids": {"whoop": "wh-9"}},
            # Intervals.icu + HealthKit: the stream is Intervals'.
            {"id": "w4", "athlete_id": ATHLETE, "source": "healthkit", "external_id": "hk-4",
             "primary_source": "intervals_icu", "source_ids": {"healthkit": "hk-4", "intervals_icu": "i4"}},
            # Intervals.icu + Garmin: can't tell whose stream it is; kept.
            {"id": "w5", "athlete_id": ATHLETE, "source": "garmin", "external_id": "g-5",
             "primary_source": "garmin", "source_ids": {"garmin": "g-5", "intervals_icu": "i5"},
             "garmin_activity_id": 5},
        ],
        "activity_streams": [
            {"id": "s1", "workout_id": "w1", "storage_path": f"{ATHLETE}/w1.json.gz"},
            {"id": "s4", "workout_id": "w4", "storage_path": f"{ATHLETE}/w4.json.gz"},
            {"id": "s5", "workout_id": "w5", "storage_path": f"{ATHLETE}/w5.json.gz"},
        ],
        "biometrics": [
            # Only WHOOP values: deleted.
            {"id": "b1", "athlete_id": ATHLETE, "date": "2026-12-01", "hrv_source": "whoop",
             "hrv_rmssd": 60, "resting_hr": 50, "recovery_score": 70,
             "metric_sources": {"hrv_rmssd": "whoop", "resting_hr": "whoop", "recovery_score": "astraphe"}},
            # WHOOP sleep + Garmin HRV: sleep values and sleep score cleared.
            {"id": "b2", "athlete_id": ATHLETE, "date": "2026-12-02", "hrv_source": "garmin",
             "hrv_rmssd": 55, "sleep_duration_min": 420, "sleep_deep_pct": 20.0, "sleep_score": 80,
             "recovery_score": 66,
             "metric_sources": {"hrv_rmssd": "garmin", "sleep_duration_min": "whoop",
                                "sleep_deep_pct": "whoop", "sleep_score": "astraphe"}},
            # Legacy row (no metric_sources): hrv_source labels every value.
            {"id": "b3", "athlete_id": ATHLETE, "date": "2026-12-03", "hrv_source": "whoop",
             "hrv_rmssd": 58, "weight_kg": 70.0, "recovery_score": 61, "readiness_score": 64,
             "metric_sources": {"weight_kg": "manual"}},
            # Untouched.
            {"id": "b4", "athlete_id": ATHLETE, "date": "2026-12-04", "hrv_source": "garmin",
             "hrv_rmssd": 50, "metric_sources": {"hrv_rmssd": "garmin"}},
        ],
        "sleep_periods": [
            {"id": "sp1", "athlete_id": ATHLETE, "source": "whoop"},
            {"id": "sp2", "athlete_id": ATHLETE, "source": "garmin"},
        ],
        "sleep_stage_segments": [{"id": "ss1", "athlete_id": ATHLETE, "source": "whoop"}],
        "heart_rate_series": [
            {"id": "h1", "athlete_id": ATHLETE, "source": "whoop"},
            {"id": "h2", "athlete_id": "other", "source": "whoop"},
        ],
        "weigh_ins": [{"id": "wi1", "athlete_id": ATHLETE, "source": "whoop"}],
    }


def test_whoop_purge_deletes_whoop_only_rows_and_strips_merged_ones():
    db = _FakeDb(_purge_tables())
    report = provider_purge.purge_provider_for_athlete(db, ATHLETE, "whoop")

    assert db.ids("workouts") == ["w2", "w3", "w4", "w5", "w9"]  # w1 gone; other athlete kept
    assert "s1" not in db.ids("activity_streams")
    assert f"{ATHLETE}/w1.json.gz" in db.removed

    w2 = db.row("workouts", "w2")
    assert w2["source_ids"] == {"garmin": "g-2"} and w2["title"] == "Ride" and w2["primary_source"] == "garmin"

    w3 = db.row("workouts", "w3")
    assert w3["source_ids"] == {"healthkit": "hk-3"}
    assert w3["primary_source"] == "healthkit"
    assert w3["title"] is None and w3["tss"] is None and w3["avg_hr"] is None  # WHOOP's metrics
    assert (w3["source"], w3["external_id"]) == ("healthkit", "hk-3")  # re-homed

    assert db.ids("biometrics") == ["b2", "b3", "b4"]
    b2 = db.row("biometrics", "b2")
    assert b2["sleep_duration_min"] is None and b2["sleep_deep_pct"] is None and b2["sleep_score"] is None
    assert b2["hrv_rmssd"] == 55 and b2["recovery_score"] == 66
    assert "sleep_duration_min" not in b2["metric_sources"]
    b3 = db.row("biometrics", "b3")
    assert b3["hrv_rmssd"] is None and b3["recovery_score"] is None and b3["readiness_score"] is None
    assert b3["weight_kg"] == 70.0 and b3["hrv_source"] is None

    assert db.ids("sleep_periods") == ["sp2"]
    assert db.ids("sleep_stage_segments") == []
    assert db.ids("heart_rate_series") == ["h2"]
    assert db.ids("weigh_ins") == []
    assert report.workouts_deleted == 1 and report.workouts_stripped == 2
    assert report.biometrics_deleted == 1 and report.biometrics_stripped == 2

    # Idempotent: a second run finds nothing more.
    again = provider_purge.purge_provider_for_athlete(db, ATHLETE, "whoop")
    assert again.workouts_deleted == 0 and again.workouts_stripped == 0 and again.biometrics_deleted == 0


def test_intervals_purge_deletes_its_stream_unless_garmin_recorded_the_workout():
    db = _FakeDb(_purge_tables())
    report = provider_purge.purge_provider_for_athlete(db, ATHLETE, "intervals_icu")
    assert "s4" not in db.ids("activity_streams") and "s5" in db.ids("activity_streams")
    assert report.ambiguous_streams_kept == 1
    w4 = db.row("workouts", "w4")
    assert w4["source_ids"] == {"healthkit": "hk-4"} and w4["primary_source"] == "healthkit"
    assert db.row("workouts", "w5")["source_ids"] == {"garmin": "g-5"}
    assert db.ids("sleep_periods") == ["sp1", "sp2"]  # nothing of Intervals' there


def test_intervals_purge_keeps_a_stream_strava_may_have_written():
    tables = _purge_tables()
    tables["workouts"].append(
        {"id": "w6", "athlete_id": ATHLETE, "source": "strava", "external_id": "66",
         "primary_source": "intervals_icu", "source_ids": {"strava": ["66"], "intervals_icu": "i6"},
         "strava_activity_id": 66}
    )
    tables["activity_streams"].append({"id": "s6", "workout_id": "w6"})
    db = _FakeDb(tables)
    provider_purge.purge_provider_for_athlete(db, ATHLETE, "intervals_icu")
    assert "s6" in db.ids("activity_streams")


def test_purge_refuses_other_providers():
    with pytest.raises(ValueError):
        provider_purge.purge_provider_for_athlete(_FakeDb(), ATHLETE, "garmin")


def test_strip_biometrics_row_without_provider_values_is_noop():
    row = {"id": "b", "hrv_source": "garmin", "hrv_rmssd": 50, "metric_sources": {"hrv_rmssd": "garmin"}}
    assert provider_purge.strip_biometrics_row(row, "whoop") == {}


# --- unlink endpoint --------------------------------------------------------------------------


_RECOMPUTE = MagicMock()


def _unlink(db, provider, **patches):
    app.dependency_overrides[get_current_athlete] = lambda: ATHLETE
    app.dependency_overrides[get_admin_db] = lambda: db
    _RECOMPUTE.reset_mock()
    try:
        with patch("app.routers.sync.invalidate_athlete_caches", AsyncMock()), patch.object(
            provider_purge, "recompute_after_provider_purge", _RECOMPUTE
        ):
            with TestClient(app) as client:
                return client.delete(f"/v1/sync/{provider}")
    finally:
        app.dependency_overrides = {}


def _with_tokens(provider):
    tables = _purge_tables()
    tables["oauth_tokens"] = [
        {"id": "t1", "athlete_id": ATHLETE, "provider": provider, "access_token": "enc-a", "refresh_token": "enc-r"},
        {"id": "t2", "athlete_id": ATHLETE, "provider": "garmin", "access_token": "enc-g"},
    ]
    return _FakeDb(tables)


def test_unlink_whoop_revokes_purges_and_deletes_tokens():
    db = _with_tokens("whoop")
    revoke = AsyncMock(return_value=True)
    with patch("app.services.whoop_backfill._load_whoop_tokens", return_value=("a", "r")), patch(
        "app.services.whoop_backfill._ensure_valid_whoop_access_token", AsyncMock(return_value="a2")
    ), patch.object(account_deletion, "revoke_whoop_token", revoke):
        res = _unlink(db, "whoop")
    assert res.status_code == 200, res.text
    assert res.json()["connected"] is False
    assert revoke.await_args.args == ("a2", "r")
    assert [t["provider"] for t in db.tables["oauth_tokens"]] == ["garmin"]
    assert "w1" not in db.ids("workouts") and db.ids("sleep_periods") == ["sp2"]
    assert not db.tables.get(cleanup_queue.TABLE)
    _RECOMPUTE.assert_called_once_with(db, ATHLETE)  # PMC / day strain rebuilt afterwards


def test_unlink_whoop_when_whoop_is_down_queues_the_revoke_and_still_unlinks():
    db = _with_tokens("whoop")
    with patch("app.services.whoop_backfill._load_whoop_tokens", return_value=("a", "r")), patch(
        "app.services.whoop_backfill._ensure_valid_whoop_access_token", AsyncMock(side_effect=RuntimeError("down"))
    ), patch.object(account_deletion, "revoke_whoop_token", AsyncMock(return_value=False)):
        res = _unlink(db, "whoop")
    assert res.status_code == 200
    jobs = db.tables[cleanup_queue.TABLE]
    assert len(jobs) == 1 and jobs[0]["kind"] == "provider_revoke"
    # The token is queued as stored (still encrypted).
    assert jobs[0]["payload"] == {
        "provider": "whoop", "access_token": "enc-a", "refresh_token": "enc-r",
        "athlete_id": ATHLETE, "token_row_id": "t1",
    }
    assert jobs[0]["next_attempt_at"]  # first try after the unlink finished
    assert [t["provider"] for t in db.tables["oauth_tokens"]] == ["garmin"]


def test_unlink_whoop_purge_failure_keeps_the_link_for_a_retry():
    db = _with_tokens("whoop")
    with patch("app.services.whoop_backfill._load_whoop_tokens", return_value=(None, None)), patch.object(
        provider_purge, "purge_provider_for_athlete", side_effect=RuntimeError("db")
    ):
        res = _unlink(db, "whoop")
    assert res.status_code == 500
    assert "WHOOP" in res.json()["detail"]
    assert [t["provider"] for t in db.tables["oauth_tokens"]] == ["whoop", "garmin"]


def test_unlink_intervals_purges_its_data():
    db = _with_tokens("intervals_icu")
    res = _unlink(db, "intervals_icu")
    assert res.status_code == 200
    assert "s4" not in db.ids("activity_streams")
    assert [t["provider"] for t in db.tables["oauth_tokens"]] == ["garmin"]


# --- WHOOP / Strava revoke helpers -------------------------------------------------------------


class _Http:
    def __init__(self, statuses):
        self.statuses, self.calls = list(statuses), []

    def __call__(self, *_a, **_k):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False

    async def delete(self, url, headers=None):
        self.calls.append(("delete", url, headers))
        return SimpleNamespace(status_code=self.statuses.pop(0))

    async def post(self, url, data=None):
        self.calls.append(("post", url, data))
        return SimpleNamespace(status_code=self.statuses.pop(0))


def test_whoop_revoke_refreshes_an_expired_token():
    http = _Http([401, 204])
    with patch.object(account_deletion.httpx, "AsyncClient", http), patch(
        "app.services.whoop.refresh_oauth_token", AsyncMock(return_value={"access_token": "new"})
    ):
        assert asyncio.run(account_deletion.revoke_whoop_token("old", "r")) is True
    assert http.calls[1][2] == {"Authorization": "Bearer new"}


def test_whoop_revoke_5xx_is_a_retry():
    with patch.object(account_deletion.httpx, "AsyncClient", _Http([503])):
        assert asyncio.run(account_deletion.revoke_whoop_token("t", "r")) is False


def test_whoop_revoke_dead_refresh_token_is_done():
    from fastapi import HTTPException

    with patch.object(account_deletion.httpx, "AsyncClient", _Http([401])), patch(
        "app.services.whoop.refresh_oauth_token", AsyncMock(side_effect=HTTPException(status_code=400))
    ):
        assert asyncio.run(account_deletion.revoke_whoop_token("t", "r")) is True


# --- deregistration hooks ----------------------------------------------------------------------


def test_deregister_providers_runs_hooks_and_queues_failures():
    db = _FakeDb({"oauth_tokens": [
        {"athlete_id": ATHLETE, "provider": "whoop", "access_token": "enc-w", "refresh_token": "enc-r"},
    ]})
    calls = []

    async def acme(admin_db, athlete_id):
        calls.append(athlete_id)
        return False

    acme_retry = AsyncMock(return_value=True)
    hook = account_deletion.ProviderHook(
        "acme", deregister=acme, snapshot=AsyncMock(return_value={"k": "v"}), retry=acme_retry
    )
    account_deletion.register_provider_hook(hook)
    try:
        with patch.object(account_deletion, "revoke_provider_grants", AsyncMock(return_value={"whoop": False, "strava": True})):
            out = asyncio.run(account_deletion.deregister_providers(db, ATHLETE))
    finally:
        account_deletion._PROVIDER_HOOKS.pop("acme", None)
    assert out == {"whoop": False, "strava": True, "acme": False}
    assert calls == [ATHLETE]
    payloads = sorted((j["payload"]["provider"], j["payload"]) for j in db.tables[cleanup_queue.TABLE])
    assert payloads[0] == ("acme", {"k": "v", "provider": "acme"})
    assert payloads[1] == ("whoop", {"access_token": "enc-w", "refresh_token": "enc-r", "athlete_id": ATHLETE, "provider": "whoop"})


def test_deregister_providers_queues_when_the_token_read_failed():
    # revoke_provider_grants returns {} when it can't read oauth_tokens; the token is still
    # there, so the revoke must be queued rather than lost when the account cascades.
    db = _FakeDb({"oauth_tokens": [
        {"id": "t1", "athlete_id": ATHLETE, "provider": "strava", "access_token": "enc-s"},
    ]})
    with patch.object(account_deletion, "revoke_provider_grants", AsyncMock(return_value={})):
        out = asyncio.run(account_deletion.deregister_providers(db, ATHLETE))
    assert out == {"strava": False}
    [job] = db.tables[cleanup_queue.TABLE]
    assert job["payload"]["provider"] == "strava" and job["payload"]["token_row_id"] == "t1"


def test_queued_revoke_is_dropped_after_a_relink():
    db = _FakeDb({
        "oauth_tokens": [{"id": "t-new", "athlete_id": "ath-2", "provider": "whoop", "external_user_id": "wu-1"}],
        cleanup_queue.TABLE: [{"id": "j1", "kind": "provider_revoke", "attempts": 0, "payload": {
            "provider": "whoop", "access_token": "enc", "athlete_id": ATHLETE,
            "token_row_id": "t-old", "external_user_id": "wu-1"}}],
    })
    retry = AsyncMock(return_value=True)
    with patch.dict(account_deletion._PROVIDER_HOOKS, {"whoop": account_deletion.ProviderHook("whoop", retry=retry)}):
        counts = asyncio.run(cleanup_queue.process_due_jobs(db))
    assert counts["done"] == 1
    retry.assert_not_awaited()


def test_queued_revoke_runs_while_the_original_token_row_remains():
    db = _FakeDb({
        "oauth_tokens": [{"id": "t-old", "athlete_id": ATHLETE, "provider": "whoop"}],
        cleanup_queue.TABLE: [{"id": "j1", "kind": "provider_revoke", "attempts": 0, "payload": {
            "provider": "whoop", "access_token": "enc", "athlete_id": ATHLETE, "token_row_id": "t-old"}}],
    })
    retry = AsyncMock(return_value=True)
    with patch.dict(account_deletion._PROVIDER_HOOKS, {"whoop": account_deletion.ProviderHook("whoop", retry=retry)}):
        asyncio.run(cleanup_queue.process_due_jobs(db))
    retry.assert_awaited_once()


def test_deregister_providers_never_raises():
    db = _FakeDb()
    db.fail_tables.add(cleanup_queue.TABLE)
    with patch.object(account_deletion, "revoke_provider_grants", AsyncMock(side_effect=RuntimeError("x"))):
        assert asyncio.run(account_deletion.deregister_providers(db, ATHLETE)) == {}


# --- Resend -----------------------------------------------------------------------------------


@pytest.fixture
def resend_on(monkeypatch):
    monkeypatch.setattr(settings, "RESEND_API_KEY", "re_test")
    monkeypatch.setattr(settings, "RESEND_AUDIENCE_ID", "aud-1")


class _ResendHttp(_Http):
    async def post(self, url, json=None, headers=None):
        self.calls.append(("post", url, json))
        return _resp(self.statuses.pop(0))

    async def delete(self, url, headers=None):
        self.calls.append(("delete", url, None))
        return _resp(self.statuses.pop(0))


def _resp(code):
    r = MagicMock(status_code=code)
    if code >= 400:
        r.raise_for_status.side_effect = RuntimeError(f"HTTP {code}")
    return r


def test_delete_contact(resend_on):
    http = _ResendHttp([200])
    with patch.object(resend_service.httpx, "AsyncClient", http):
        assert asyncio.run(resend_service.delete_marketing_contact("a+b@x.com")) is True
    assert http.calls == [("delete", "https://api.resend.com/audiences/aud-1/contacts/a%2Bb@x.com", None)]


def test_delete_contact_404_is_done_and_500_is_retry(resend_on):
    with patch.object(resend_service.httpx, "AsyncClient", _ResendHttp([404])):
        assert asyncio.run(resend_service.delete_marketing_contact("a@x.com")) is True
    with patch.object(resend_service.httpx, "AsyncClient", _ResendHttp([500])):
        assert asyncio.run(resend_service.delete_marketing_contact("a@x.com")) is False


def test_contacts_unconfigured_is_a_noop(monkeypatch):
    monkeypatch.setattr(settings, "RESEND_API_KEY", None)
    assert asyncio.run(resend_service.delete_marketing_contact("a@x.com")) is True


def test_email_change_moves_an_opted_in_contact(resend_on):
    http = _ResendHttp([200, 200])
    with patch.object(resend_service.httpx, "AsyncClient", http):
        assert asyncio.run(resend_service.change_marketing_contact_email("old@x.com", "new@x.com", True)) is True
    assert http.calls[0][0] == "delete" and http.calls[0][1].endswith("/old@x.com")
    assert http.calls[1] == ("post", "https://api.resend.com/audiences/aud-1/contacts", {"email": "new@x.com", "unsubscribed": False})


def test_email_change_opted_out_only_removes_the_old_contact(resend_on):
    http = _ResendHttp([200])
    with patch.object(resend_service.httpx, "AsyncClient", http):
        assert asyncio.run(resend_service.change_marketing_contact_email("old@x.com", "new@x.com", False)) is True
    assert len(http.calls) == 1


# --- retry queue ------------------------------------------------------------------------------


def test_backoff_grows_and_caps():
    assert cleanup_queue.backoff_seconds(1) == 300
    assert cleanup_queue.backoff_seconds(2) == 600
    assert cleanup_queue.backoff_seconds(20) == 24 * 3600


def test_process_due_jobs_runs_each_kind(resend_on):
    db = _FakeDb({
        "athletes": [{"user_id": "u-2", "privacy_settings": {"marketing": True}}],
        cleanup_queue.TABLE: [
            {"id": "j1", "kind": "storage", "attempts": 0,
             "payload": {"athlete_id": ATHLETE, "user_id": USER, "buckets": ["activity-streams"]}},
            {"id": "j2", "kind": "resend_contact", "attempts": 0,
             "payload": {"action": "email_change", "user_id": "u-2", "old_email": "o@x.com", "new_email": "n@x.com"}},
            {"id": "j3", "kind": "provider_revoke", "attempts": 0,
             "payload": {"provider": "whoop", "access_token": "enc"}},
            {"id": "j4", "kind": "resend_contact", "attempts": 0, "payload": {"action": "delete", "email": "d@x.com"}},
        ],
    })
    http = _ResendHttp([200, 200, 503])  # email change ok (delete + add); the delete fails
    whoop_retry = AsyncMock(return_value=True)
    hook = account_deletion.ProviderHook("whoop", retry=whoop_retry, snapshot=account_deletion._whoop_snapshot)
    with patch.object(resend_service.httpx, "AsyncClient", http), patch.dict(
        account_deletion._PROVIDER_HOOKS, {"whoop": hook}
    ):
        counts = asyncio.run(cleanup_queue.process_due_jobs(db))
    assert counts == {"done": 3, "retry": 1, "gave_up": 0}
    assert db.ids(cleanup_queue.TABLE) == ["j4"]
    j4 = db.row(cleanup_queue.TABLE, "j4")
    assert j4["last_error"] == "failed" and j4["next_attempt_at"]
    whoop_retry.assert_awaited_once_with({"provider": "whoop", "access_token": "enc"})
    assert ("post", "https://api.resend.com/audiences/aud-1/contacts", {"email": "n@x.com", "unsubscribed": False}) in http.calls


def test_failing_job_is_dropped_after_max_attempts():
    db = _FakeDb({cleanup_queue.TABLE: [
        {"id": "j1", "kind": "storage", "attempts": cleanup_queue.MAX_ATTEMPTS - 1,
         "payload": {"athlete_id": ATHLETE, "user_id": USER}},
    ]})
    db.fail_buckets.add("activity-streams")
    counts = asyncio.run(cleanup_queue.process_due_jobs(db))
    assert counts == {"done": 0, "retry": 0, "gave_up": 1}
    assert db.ids(cleanup_queue.TABLE) == []


def test_unknown_kind_is_dropped():
    db = _FakeDb({cleanup_queue.TABLE: [{"id": "j1", "kind": "mystery", "attempts": 0, "payload": {}}]})
    assert asyncio.run(cleanup_queue.process_due_jobs(db))["done"] == 1


def test_enqueue_failure_never_raises():
    db = _FakeDb()
    db.fail_tables.add(cleanup_queue.TABLE)
    assert cleanup_queue.enqueue_resend_delete(db, "a@x.com") is False


# --- DELETE /v1/athlete with every third party down ----------------------------------------------


def test_account_deletion_succeeds_and_queues_when_third_parties_are_down(resend_on):
    db = _FakeDb({
        "athletes": [{"id": ATHLETE, "user_id": USER}],
        "oauth_tokens": [{"athlete_id": ATHLETE, "provider": "whoop", "access_token": "enc-w"}],
    })
    db.fail_buckets.update({"activity-streams", "coach-uploads"})
    db.auth = SimpleNamespace(admin=SimpleNamespace(delete_user=MagicMock()))
    app.dependency_overrides[get_current_athlete] = lambda: ATHLETE
    app.dependency_overrides[get_recently_authenticated_user] = lambda: SimpleNamespace(id=USER, email="me@x.com")
    app.dependency_overrides[get_user_db] = lambda: db
    app.dependency_overrides[get_admin_db] = lambda: db
    try:
        with patch.object(account_deletion, "revoke_provider_grants", AsyncMock(return_value={"whoop": False})), patch.object(
            resend_service.httpx, "AsyncClient", _ResendHttp([503])
        ), patch.object(account_deletion, "clear_account_caches", AsyncMock(return_value=0)):
            with TestClient(app) as client:
                res = client.delete("/v1/athlete")
    finally:
        app.dependency_overrides = {}
    assert res.status_code == 200, res.text
    db.auth.admin.delete_user.assert_called_once_with(USER)
    kinds = sorted(j["kind"] for j in db.tables[cleanup_queue.TABLE])
    assert kinds == ["provider_revoke", "resend_contact", "storage"]
    storage = next(j for j in db.tables[cleanup_queue.TABLE] if j["kind"] == "storage")
    assert storage["payload"] == {"athlete_id": ATHLETE, "user_id": USER, "buckets": ["activity-streams", "coach-uploads"]}
    resend = next(j for j in db.tables[cleanup_queue.TABLE] if j["kind"] == "resend_contact")
    assert resend["payload"] == {"action": "delete", "email": "me@x.com"}
