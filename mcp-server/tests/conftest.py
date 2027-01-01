"""Shared fixtures for the MCP server test suite.

Reuses backend/tests/conftest.py's hermetic fake Supabase client and MOCK_ATHLETE_ID
constant directly (see docs/MCP_SERVER.md's reuse strategy) so both test suites agree on
what "a fake athlete" looks like. Loaded by explicit file path (not `from tests.conftest
import ...`) because backend/tests/ and mcp-server/tests/ are both literally named `tests`
— a plain package import would collide between the two. What doesn't transfer from
backend's conftest is its FastAPI dependency-override half — MCP has no Depends graph, so
`fake_authenticated_call` below is this suite's own equivalent: it monkeypatches the two
seams `astraphe_mcp.tools._call.call_handler` actually reads from (get_access_token and
get_scoped_db) rather than overriding a FastAPI dependency.
"""
from __future__ import annotations

import importlib.util
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

_BACKEND_CONFTEST_PATH = Path(__file__).resolve().parent.parent.parent / "backend" / "tests" / "conftest.py"
_spec = importlib.util.spec_from_file_location("backend_tests_conftest", _BACKEND_CONFTEST_PATH)
_backend_conftest = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_backend_conftest)

_FakeSupabaseClient = _backend_conftest._FakeSupabaseClient
MOCK_ATHLETE_ID = _backend_conftest.MOCK_ATHLETE_ID

FAKE_USER_ID = "fake-user-id-0000-0000-000000000000"
FAKE_ACCESS_TOKEN = "fake-access-token"


@pytest.fixture(autouse=True)
def reset_athlete_id_cache():
    """astraphe_mcp.db._athlete_id_cache is a process-global dict keyed on access token —
    same kind of test-pollution risk backend/tests/conftest.py resets for its own
    globals (_ip_rate_limiter, gemini_quota). Different tests reusing the same literal
    token string would otherwise see a stale cached athlete_id from an earlier test."""
    from astraphe_mcp.db import _athlete_id_cache

    _athlete_id_cache.clear()
    yield
    _athlete_id_cache.clear()


@pytest.fixture(autouse=True)
def reset_mcp_rate_limiter():
    """astraphe_mcp.tools._call's RateLimiter singleton is process-global too (same
    reasoning as reset_athlete_id_cache above) — its in-memory sliding window persists
    across tests in the same pytest session. Every test in this suite uses the same
    MOCK_ATHLETE_ID, so without resetting this, enough tool-calling tests in one run
    would start tripping MCP_RATE_LIMIT_RPM and failing for reasons unrelated to what
    they're actually testing."""
    from astraphe_mcp.tools._call import _rate_limiter

    _rate_limiter()._memory.clear()
    yield
    _rate_limiter()._memory.clear()


@pytest.fixture
def mock_athlete_id() -> str:
    return MOCK_ATHLETE_ID


@pytest.fixture
def fake_db() -> _FakeSupabaseClient:
    db = _FakeSupabaseClient()
    db.auth.get_user.return_value = SimpleNamespace(user=SimpleNamespace(id=FAKE_USER_ID))
    # _FakeSupabaseClient seeds a few tables already (see backend/tests/conftest.py);
    # add the athletes row resolve_athlete_id() looks up.
    db._table_seeds["athletes"] = [{"id": MOCK_ATHLETE_ID, "user_id": FAKE_USER_ID}]
    real_rpc = db.rpc

    def rpc(name, params=None, *a, **k):
        if name == "mcp_score_inputs_blocked":
            return _FakeQuery(fake_score_inputs_blocked(db, params or {}))
        if name == "mcp_load_blocked_since":
            return _FakeScalar(fake_load_blocked_since(db, params or {}))
        return real_rpc(name, params, *a, **k)

    db.rpc = rpc
    return db


_FakeQuery = _backend_conftest._FakeSupabaseQuery


class _FakeScalar:
    """rpc() of a function returning one scalar: PostgREST answers with the bare value."""

    def __init__(self, value):
        self._value = value

    def execute(self):
        return SimpleNamespace(data=self._value)
_CHAIN_DAYS = 60


def _utc_day_start(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)


def fake_score_inputs_blocked(db, params: dict) -> list[dict]:
    """Python stand-in for public.mcp_score_inputs_blocked (migration 20270101200300) over
    the fake's seeded tables, which the fake shows unfiltered (as the definer function sees
    them). Blocked = the p_blocked the MCP server passes (the SQL also unions
    mcp_blocked_sources(); checked against Postgres separately). Keep the windows in step."""
    from astraphe_mcp.sources import workout_providers

    blocked = set(params.get("p_blocked") or ())
    days = sorted({date.fromisoformat(str(d)) for d in params.get("p_dates") or ()})
    if not blocked:
        return [{"day": d.isoformat(), "sleep_blocked": False, "recovery_blocked": False,
                 "readiness_blocked": False, "strain_blocked": False} for d in days]
    seeds = db._table_seeds

    def day_of(r):
        return date.fromisoformat(str(r.get("date"))[:10])

    hr = [day_of(r) for r in seeds.get("heart_rate_series", []) if r.get("source") in blocked]

    def workout_blocked(w):
        if workout_providers(w) & blocked:
            return True
        if w.get("source") == "hr_detected":
            wd = _ts(w).date()
            return any(wd - timedelta(days=1) <= h <= wd + timedelta(days=1) for h in hr)
        return False

    workouts = [_ts(w) for w in seeds.get("workouts", []) if w.get("started_at") and workout_blocked(w)]
    bio = []
    for r in seeds.get("biometrics", []):
        ms = r.get("metric_sources") if isinstance(r.get("metric_sources"), dict) else {}
        if ({*ms.values(), r.get("hrv_source")} - {None}) & blocked:
            bio.append(day_of(r))
    sleep = [
        day_of(r) for t in ("sleep_periods", "sleep_stage_segments")
        for r in seeds.get(t, []) if r.get("source") in blocked
    ]

    out = []
    for d in days:
        lo, hi = d - timedelta(days=_CHAIN_DAYS), d + timedelta(days=1)
        sleep_in = (
            any(lo <= b <= hi for b in bio) or any(lo <= s <= hi for s in sleep)
            or any(lo - timedelta(days=1) <= h <= hi for h in hr)
            or any(_utc_day_start(lo - timedelta(days=1)) <= t < _utc_day_start(d + timedelta(days=2)) for t in workouts)
        )
        load_in = any(t < _utc_day_start(d + timedelta(days=2)) for t in workouts)
        strain_in = (
            any(d - timedelta(days=1) <= h <= hi for h in hr)
            or any(_utc_day_start(d - timedelta(days=1)) <= t < _utc_day_start(d + timedelta(days=2)) for t in workouts)
        )
        out.append({"day": d.isoformat(), "sleep_blocked": sleep_in, "recovery_blocked": sleep_in or load_in,
                    "readiness_blocked": sleep_in or load_in, "strain_blocked": strain_in})
    return out


def fake_load_blocked_since(db, params: dict) -> bool:
    """Python stand-in for public.mcp_load_blocked_since (migration 20270101200300) over the
    fake's unfiltered workouts: any workout started at or after p_since with a provider in
    p_blocked (hr_detected: a blocked all-day heart rate within a day of its start)."""
    from astraphe_mcp.sources import workout_providers

    blocked = set(params.get("p_blocked") or ())
    since = datetime.fromisoformat(str(params["p_since"]).replace("Z", "+00:00"))
    if not blocked:
        return False
    seeds = db._table_seeds
    hr = [
        date.fromisoformat(str(r.get("date"))[:10])
        for r in seeds.get("heart_rate_series", []) if r.get("source") in blocked
    ]
    for w in seeds.get("workouts", []):
        if not w.get("started_at") or _ts(w) < since:
            continue
        if workout_providers(w) & blocked:
            return True
        if w.get("source") == "hr_detected":
            wd = _ts(w).date()
            if any(wd - timedelta(days=1) <= h <= wd + timedelta(days=1) for h in hr):
                return True
    return False


def _ts(w: dict) -> datetime:
    dt = datetime.fromisoformat(str(w["started_at"]).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@pytest.fixture
def fake_authenticated_call(monkeypatch, fake_db):
    """Makes astraphe_mcp.tools._call.call_handler() act as if FAKE_ACCESS_TOKEN belongs
    to MOCK_ATHLETE_ID, backed by fake_db, without needing a real MCP request/transport."""
    from mcp.server.auth.provider import AccessToken

    fixed_token = AccessToken(
        token=FAKE_ACCESS_TOKEN,
        client_id="test-client",
        scopes=["astraphe:read"],
        subject=FAKE_USER_ID,
    )
    monkeypatch.setattr("astraphe_mcp.tools._call.get_access_token", lambda: fixed_token)
    monkeypatch.setattr("astraphe_mcp.tools._call.get_scoped_db", lambda _token: fake_db)
    return fake_db
