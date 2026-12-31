import os

# Before the app is imported: never start real background loops (WHOOP token refresh,
# Garmin poll, startup backfills) from tests; they'd run against whatever database
# backend/.env points at and could rotate real provider tokens. Tests also run as
# development unless the environment says otherwise (the app default is production).
os.environ["BACKGROUND_LOOPS_ENABLED"] = "false"
# Never read backend/.env: a developer's real keys changed test behaviour (35 failures)
# and pointed some tests at the live local database.
os.environ["ASTRAPHE_IGNORE_DOTENV"] = "1"
os.environ.setdefault("APP_ENV", "development")
# No tracing exporter from tests, even if the shell exports one (tests/test_tracing.py
# injects its own in-memory provider).
for _otel_var in ("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
    os.environ.pop(_otel_var, None)

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from app.config import settings
from app.main import app
from app.dependencies import (
    get_current_athlete,
    get_current_gemini_model,
    get_current_user_tier,
    get_user_config,
    get_user_db,
    require_ai_rate_limit,
    UserConfig,
)

# The UUID we want to return whenever the API asks for the current authenticated user
MOCK_ATHLETE_ID = "550e8400-e29b-41d4-a716-446655440000"

def override_get_current_athlete():
    """Mock authentication dependency that returns a fixed athlete ID."""
    return MOCK_ATHLETE_ID


def override_get_current_user_tier():
    """Coach and plan routes require premium in tests."""
    return "premium"


def override_get_user_config():
    """Mock combined auth/config dependency used by coach routes."""
    return UserConfig(
        user_id="fake-user-id",
        tier="premium",
        gemini_model="gemini-flash-lite-test",
        gemini_analysis_model="gemini-flash-lite-test",
        rate_limit_rpm=1000,
        rate_limit_rph=1000,
        is_admin=False,
    )


async def override_require_ai_rate_limit():
    return None


@pytest.fixture(autouse=True)
def ai_messages_use_test_db(monkeypatch):
    """Coach replies are written with the service-role client in production; in tests
    write them to whatever fake db the test passed, never a real Supabase."""
    from app.routers import coach as coach_router

    monkeypatch.setattr(coach_router, "_ai_message_writer", lambda db: db)


@pytest.fixture(autouse=True)
def oauth_state_secret(monkeypatch):
    """OAuth state is HMAC-signed. Locally the signer falls back to the service-role
    key from backend/.env, but CI has no secrets, so give every test a fixed one.
    Tests about a missing secret clear it themselves."""
    monkeypatch.setattr(settings, "OAUTH_STATE_SECRET", "test-oauth-state-secret")


@pytest.fixture(autouse=True)
def fresh_athlete_id_cache():
    """user -> athlete ids are cached per process; tests mock different mappings."""
    from app import dependencies

    dependencies._athlete_ids.clear()
    yield
    dependencies._athlete_ids.clear()


@pytest.fixture(autouse=True)
def fresh_user_config_and_timezone_caches():
    """GoTrue config fields and timezone offsets are cached per process; tests mock
    different users and offsets."""
    from app import dependencies
    from app.services import time_utils

    dependencies.clear_user_config_cache()
    time_utils.clear_timezone_offset_cache()
    yield
    dependencies.clear_user_config_cache()
    time_utils.clear_timezone_offset_cache()


@pytest.fixture(autouse=True)
def fresh_gym_rate_cache():
    """Strength / mobility TSS-per-hour rates are cached per process too."""
    from app.services import planned_tss_rates

    planned_tss_rates.clear_cache()
    yield
    planned_tss_rates.clear_cache()


@pytest.fixture(autouse=True)
def disable_startup_backfills(monkeypatch):
    """Prevent TestClient startup from scheduling real Strava/WHOOP API backfills."""
    monkeypatch.setattr(settings, "STRAVA_STARTUP_BACKFILL_ENABLED", False)
    monkeypatch.setattr(settings, "WHOOP_STARTUP_BACKFILL_ENABLED", False)


@pytest.fixture(autouse=True)
def reset_oauth_token_encryption_key(monkeypatch):
    """
    Force OAUTH_TOKEN_ENCRYPTION_KEY off for every test by default, regardless
    of what a developer has set in their local backend/.env. Without this, any
    test asserting on a plaintext access_token/refresh_token value (e.g. WHOOP
    refresh tests) spuriously fails as soon as encryption is configured
    locally, since app.services.token_crypto reads the same global `settings`
    the tests import. Tests that specifically exercise encryption set the key
    themselves via monkeypatch (see test_garmin.py, test_token_crypto.py).
    """
    monkeypatch.setattr(settings, "OAUTH_TOKEN_ENCRYPTION_KEY", None)
    from app.services import token_crypto

    token_crypto._fernet.cache_clear()
    yield
    token_crypto._fernet.cache_clear()


@pytest.fixture(autouse=True)
def reset_ip_rate_limiter():
    """
    app.main._ip_rate_limiter is a process-global in-memory RateLimiter shared by
    every TestClient(app) instance across the whole test session. Without a reset,
    hundreds of router tests hitting real endpoints eventually trip its sliding
    window and later tests start seeing spurious 429s. Clear its state before and
    after each test so tests stay independent of run order/volume.
    """
    from app.main import _ip_rate_limiter
    from app import dependencies
    from app.routers import analysis

    limiters = (_ip_rate_limiter, dependencies._rate_limiter, analysis._analysis_limiter)
    for lim in limiters:
        lim._memory.clear()
    yield
    for lim in limiters:
        lim._memory.clear()


@pytest.fixture(autouse=True)
def reset_gemini_quota():
    """
    app.services.gemini_quota._call_times is the same kind of process-global,
    in-memory state as _ip_rate_limiter above: a per-model deque of real
    wall-clock call timestamps, shared across every test in the session.
    gemini_quota.wait_for_slot() is on the hot path of ai_coach.py, memory.py,
    and analysis_cache.py — any test that reaches it unmocked (directly or via
    a real, un-patched call chain) records a timestamp there. Left unreset,
    a large enough test run risks tripping a model's tracked RPM budget and
    making a later, unrelated test either sleep in real time (wait_for_slot
    polls in up-to-1s increments) or raise GeminiQuotaExceededError outright —
    exactly the kind of run-order/volume-dependent flakiness
    reset_ip_rate_limiter exists to prevent for the IP limiter.
    """
    from app.services import gemini_quota

    gemini_quota._call_times.clear()
    yield
    gemini_quota._call_times.clear()


def consented_adult_state():
    """A 30-year-old with every required consent at its current version."""
    from datetime import date
    from app.models.consent import CONSENT_VERSIONS
    from app.services.consents import ConsentState

    return ConsentState(
        date_of_birth=date(1995, 6, 1),
        active={k: {"id": f"c-{k}", "kind": k, "version": v} for k, v in CONSENT_VERSIONS.items() if k != "parental_consent"},
    )


@pytest.fixture(autouse=True)
def consents_granted(request, monkeypatch):
    """Gated routes (require_consents) see a fully consented adult unless a test is
    marked ``real_consents`` (test_consents.py), which reads its own fake db."""
    if request.node.get_closest_marker("real_consents"):
        yield
        return
    from app.services import consents as consent_service

    monkeypatch.setattr(consent_service, "load_consent_state", lambda db, athlete_id: consented_adult_state())
    yield


@pytest.fixture
def client():
    """Provides a test client with bypassed authentication."""
    # Tell FastAPI to use our mock function instead of checking for a Supabase JWT
    app.dependency_overrides[get_current_athlete] = override_get_current_athlete
    app.dependency_overrides[get_current_user_tier] = override_get_current_user_tier
    app.dependency_overrides[get_user_config] = override_get_user_config
    app.dependency_overrides[require_ai_rate_limit] = override_require_ai_rate_limit

    # Yield the client so tests can use it
    with TestClient(app) as test_client:
        yield test_client

    # Clean up the overrides after the tests finish
    app.dependency_overrides = {}

@pytest.fixture
def test_athlete_id():
    """A standard UUID for consistent testing across modules."""
    return MOCK_ATHLETE_ID


# ---------------------------------------------------------------------------
# Fake Supabase client for hermetic router tests
# ---------------------------------------------------------------------------


class _FakeSupabaseQuery:
    """Minimal chainable fake matching the supabase-py table/rpc surface used in routes."""

    def __init__(self, rows: list[dict] | None = None, fake_id: str = "fake-row-id"):
        self._rows: list[dict] = list(rows) if rows is not None else []
        self._single_mode = False
        self._fake_id = fake_id

    # Mutating ops --------------------------------------------------------
    def insert(self, payload, *_a, **_k):
        # Echo back what was inserted, ensuring an id is present so route code
        # that reads `res.data[0]["id"]` keeps working.
        if isinstance(payload, dict):
            row = {**payload}
            row.setdefault("id", self._fake_id)
            self._rows = [row]
        elif isinstance(payload, list):
            self._rows = [
                {**r, "id": r.get("id") or self._fake_id} for r in payload
            ]
        return self

    def update(self, *_a, **_k):
        return self

    def delete(self, *_a, **_k):
        return self

    # Read-side filters (all no-ops on the fake) --------------------------
    def select(self, *_a, **_k):
        return self

    def eq(self, *_a, **_k):
        return self

    def neq(self, *_a, **_k):
        return self

    def gt(self, *_a, **_k):
        return self

    def gte(self, *_a, **_k):
        return self

    def lt(self, *_a, **_k):
        return self

    def lte(self, *_a, **_k):
        return self

    def in_(self, *_a, **_k):
        return self

    def order(self, *_a, **_k):
        return self

    def limit(self, *_a, **_k):
        return self

    def range(self, *_a, **_k):
        return self

    def single(self):
        self._single_mode = True
        return self

    def maybe_single(self):
        self._single_mode = True
        self._maybe_single = True
        return self

    def execute(self):
        if self._single_mode:
            if not self._rows and getattr(self, "_maybe_single", False):
                # Real postgrest: maybe_single().execute() returns None (not data=None)
                # when no row matches.
                return None
            data = self._rows[0] if self._rows else None
        else:
            data = self._rows
        return SimpleNamespace(data=data)


class _FakeSupabaseClient:
    """Minimal in-memory stand-in for the supabase-py Client."""

    # Per-table fake row id used when an insert payload doesn't supply one.
    _FAKE_IDS: dict[str, str] = {
        "coach_conversations": "00000000-0000-4000-8000-0000000000fc",
        "coach_messages": "fake-message-id",
    }

    def __init__(self):
        # Pre-seeded rows per table so reads return realistic shapes.
        # Routes mainly need: a coach_conversations row that looks "untitled"
        # so title-setting logic exercises both branches.
        self._table_seeds: dict[str, list[dict]] = {
            "coach_conversations": [
                {"id": "00000000-0000-4000-8000-0000000000fc", "athlete_id": MOCK_ATHLETE_ID, "title": None}
            ],
            "coach_messages": [],
        }
        # Some code paths reach for these directly; provide harmless mocks.
        self.auth = MagicMock()
        self.postgrest = MagicMock()
        self.storage = MagicMock()

    def table(self, name: str) -> _FakeSupabaseQuery:
        return _FakeSupabaseQuery(
            rows=self._table_seeds.get(name, []),
            fake_id=self._FAKE_IDS.get(name, "fake-row-id"),
        )

    def rpc(self, *_a, **_k) -> _FakeSupabaseQuery:
        return _FakeSupabaseQuery([])


@pytest.fixture
def fake_db() -> _FakeSupabaseClient:
    return _FakeSupabaseClient()


@pytest.fixture
def coach_client(fake_db):
    """
    Test client with auth, DB, and Gemini-model dependencies all stubbed.
    Use this for any router test that hits an endpoint depending on
    get_user_db or get_current_gemini_model.
    """
    app.dependency_overrides[get_current_athlete] = override_get_current_athlete
    app.dependency_overrides[get_current_user_tier] = override_get_current_user_tier
    app.dependency_overrides[get_user_config] = override_get_user_config
    app.dependency_overrides[get_user_db] = lambda: fake_db
    app.dependency_overrides[get_current_gemini_model] = lambda: "gemini-flash-lite-test"
    app.dependency_overrides[require_ai_rate_limit] = override_require_ai_rate_limit

    with TestClient(app) as test_client:
        yield test_client

    app.dependency_overrides = {}

@pytest.fixture(autouse=True)
def fresh_coach_context_cache():
    """The coach caches each athlete's biometrics/profile/training load per process;
    tests stub those summaries differently for the same athlete id."""
    from app.services import ai_coach

    ai_coach._context_parts_cache.clear()
    ai_coach._coach_instructions_cache = None
    yield
    ai_coach._context_parts_cache.clear()
    ai_coach._coach_instructions_cache = None


@pytest.fixture
def gemini_opt_in(monkeypatch):
    """The self-hoster opt-in that is the only way any code path reaches Gemini:
    ALLOW_GEMINI=true, a paid key (GEMINI_FREE_TIER=false) and LLM_PROVIDER=gemini.
    Default config is local-only (see test_local_only_ai.py)."""
    monkeypatch.setattr(settings, "ALLOW_GEMINI", True)
    monkeypatch.setattr(settings, "GEMINI_FREE_TIER", False)
    monkeypatch.setattr(settings, "LLM_PROVIDER", "gemini")
    return settings
