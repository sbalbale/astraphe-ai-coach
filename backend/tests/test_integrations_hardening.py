"""
Regression tests for integration hardening: Intervals.icu athlete-id validation and
upstream error mapping, fail-closed OAuth state nonce check, explicit web_return
hosts, Garmin webhook replay dedupe, and MultiFernet token-key rotation.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.config import settings
from app.dependencies import get_admin_db, get_current_athlete
from app.main import app
from app.routers import sync as sync_router
from app.services import intervals_icu, oauth_state, token_crypto


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Intervals.icu (L5)


@pytest.mark.parametrize("raw", ["i12345", "I12345", "12345", "0", "  i42  "])
def test_intervals_athlete_id_accepts_real_formats(raw):
    assert intervals_icu.validate_athlete_id(raw) == raw.strip().lower()


def test_intervals_backfill_now_rejects_stored_bad_id_before_scheduling(monkeypatch):
    spawned = MagicMock()
    monkeypatch.setattr(sync_router, "spawn_background", spawned)
    db = MagicMock()
    query = db.table.return_value.select.return_value.eq.return_value.eq.return_value
    query.maybe_single.return_value.execute.return_value = SimpleNamespace(
        data={"access_token": "secret", "external_user_id": "i1/../x"}
    )
    with pytest.raises(HTTPException) as exc:
        _run(sync_router.intervals_icu_backfill_now(days=30, athlete_id="athlete-1", admin_db=db))
    assert exc.value.status_code == 400
    assert "reconnect" in exc.value.detail
    spawned.assert_not_called()


@pytest.mark.parametrize(
    "raw",
    ["", "i", "../admin", "i123/../../x", "i123?x=1", "i123#frag", "i12 3", "abc", "i%2F1", "i" + "1" * 16],
)
def test_intervals_athlete_id_rejects_path_injection(raw):
    with pytest.raises(HTTPException) as exc:
        intervals_icu.validate_athlete_id(raw)
    assert exc.value.status_code == 400


def _capture_paths(monkeypatch):
    paths: list[str] = []

    async def fake_get_json(path, *_a, **_k):
        paths.append(path)
        return []

    monkeypatch.setattr(intervals_icu, "_get_json", fake_get_json)
    return paths


def test_fetch_biometrics_and_activities_refuse_bad_athlete_id(monkeypatch):
    paths = _capture_paths(monkeypatch)
    from datetime import date

    for fn in (intervals_icu.fetch_biometrics, intervals_icu.fetch_activity_summaries):
        with pytest.raises(HTTPException):
            _run(fn("../../v1/athlete/i999", "key", date(2026, 1, 1), date(2026, 1, 2)))
    assert paths == []

    _run(intervals_icu.fetch_biometrics("i123", "key", date(2026, 1, 1), date(2026, 1, 2)))
    assert paths == ["/v1/athlete/i123/wellness"]


def test_fetch_activity_streams_escapes_activity_id(monkeypatch):
    paths = _capture_paths(monkeypatch)
    _run(intervals_icu.fetch_activity_streams("a/../b?c", "key"))
    assert paths == ["/v1/activity/a%2F..%2Fb%3Fc/streams.json"]


@pytest.mark.parametrize("upstream", [401, 403])
def test_intervals_credential_errors_become_400_reconnect(upstream):
    err = intervals_icu._intervals_error(SimpleNamespace(status_code=upstream, text="token=abc"), "wellness fetch")
    assert err.status_code == 400
    assert "reconnect Intervals.icu" in err.detail
    assert "token=abc" not in err.detail


def test_fetch_activity_streams_still_treats_upstream_404_as_unavailable(monkeypatch):
    async def fake_get_json(*_a, **_k):
        raise intervals_icu._intervals_error(SimpleNamespace(status_code=404, text="nope"), "streams")

    monkeypatch.setattr(intervals_icu, "_get_json", fake_get_json)
    assert _run(intervals_icu.fetch_activity_streams("i1", "key")) == {}


def test_intervals_connect_rejects_malformed_athlete_id_before_calling_upstream(monkeypatch):
    verify = AsyncMock()
    monkeypatch.setattr(sync_router.intervals_icu_service, "verify_credentials", verify)
    app.dependency_overrides[get_current_athlete] = lambda: "athlete-1"
    app.dependency_overrides[get_admin_db] = lambda: MagicMock()
    try:
        res = TestClient(app).post(
            "/v1/sync/intervals-icu/connect",
            json={"intervals_athlete_id": "i1/../../admin", "api_key": "k"},
        )
    finally:
        app.dependency_overrides.clear()
    assert res.status_code == 400
    verify.assert_not_called()


# ---------------------------------------------------------------------------
# OAuth state nonce: fail closed in production without Redis


def test_consume_nonce_fails_closed_in_production_without_redis(monkeypatch):
    monkeypatch.setattr(settings, "APP_ENV", "production")
    monkeypatch.setattr(oauth_state, "get_redis", lambda: None)
    with pytest.raises(oauth_state.OAuthStateUnavailable):
        _run(oauth_state.consume_nonce("n1"))


def test_consume_nonce_fails_closed_in_production_on_redis_error(monkeypatch):
    monkeypatch.setattr(settings, "APP_ENV", "production")
    redis = SimpleNamespace(set=AsyncMock(side_effect=ConnectionError("down")))
    monkeypatch.setattr(oauth_state, "get_redis", lambda: redis)
    with pytest.raises(oauth_state.OAuthStateUnavailable):
        _run(oauth_state.consume_nonce("n1"))


def test_consume_nonce_degrades_outside_production(monkeypatch):
    monkeypatch.setattr(settings, "APP_ENV", "development")
    monkeypatch.setattr(oauth_state, "get_redis", lambda: None)
    assert _run(oauth_state.consume_nonce("n1")) is True


def test_consume_nonce_rejects_reuse_with_redis(monkeypatch):
    monkeypatch.setattr(settings, "APP_ENV", "production")
    redis = SimpleNamespace(set=AsyncMock(side_effect=[True, None]))
    monkeypatch.setattr(oauth_state, "get_redis", lambda: redis)
    assert _run(oauth_state.consume_nonce("n1")) is True
    assert _run(oauth_state.consume_nonce("n1")) is False


def test_consume_nonce_rejects_empty_nonce(monkeypatch):
    monkeypatch.setattr(settings, "APP_ENV", "development")
    assert _run(oauth_state.consume_nonce("")) is False


def test_oauth_callback_returns_503_when_nonce_check_unavailable(monkeypatch, oauth_state_secret):
    monkeypatch.setattr(settings, "APP_ENV", "production")
    monkeypatch.setattr(oauth_state, "get_redis", lambda: None)
    state = oauth_state.sign_state("athlete-1", "strava")
    with pytest.raises(HTTPException) as exc:
        _run(sync_router._athlete_from_oauth_state(state, "strava"))
    assert exc.value.status_code == 503


# ---------------------------------------------------------------------------
# Garmin webhook replay dedupe


class _FakeRedis:
    def __init__(self):
        self.store: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    async def delete(self, key):
        self.store.pop(key, None)

    async def exists(self, key):
        return int(key in self.store)

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.store:
            return None
        self.store[key] = value
        self.ttls[key] = ex
        return True


_GARMIN_HOOK = "/v1/sync/garmin/webhook/hook-tok"
_JSON = {"content-type": "application/json"}


def test_garmin_webhook_replayed_body_is_acknowledged_but_not_processed(monkeypatch):
    from app.services import garmin_official_jobs

    redis = _FakeRedis()
    monkeypatch.setattr(garmin_official_jobs, "get_redis", lambda: redis)
    monkeypatch.setattr(sync_router.settings, "GARMIN_WEBHOOK_PATH_TOKEN", "hook-tok")
    lookup = AsyncMock(return_value={"saved": 0, "skipped": 1, "failed": 0})
    monkeypatch.setattr(sync_router.garmin_official_ingest, "process_notification", lookup)
    app.dependency_overrides[get_admin_db] = lambda: MagicMock()
    body = json.dumps({"bodyComps": [{"userId": "g1", "weightInGrams": 70000}]}).encode()
    try:
        client = TestClient(app)
        first = client.post(_GARMIN_HOOK, content=body, headers=_JSON)
        second = client.post(_GARMIN_HOOK, content=body, headers=_JSON)
    finally:
        app.dependency_overrides.clear()
    assert first.status_code == 200
    assert second.status_code == 200
    assert lookup.call_count == 1
    # Remembered once processed (not on receipt), for the dedupe window.
    key = f"garmin_webhook_seen:{hashlib.sha256(body).hexdigest()}"
    assert redis.ttls[key] == sync_router.GARMIN_WEBHOOK_DEDUPE_TTL_SEC == garmin_official_jobs.WEBHOOK_DONE_TTL_S


def test_garmin_webhook_failed_run_is_not_marked_seen_so_redelivery_is_processed(monkeypatch):
    from app.services import garmin_official_jobs

    redis = _FakeRedis()
    monkeypatch.setattr(garmin_official_jobs, "get_redis", lambda: redis)
    monkeypatch.setattr(sync_router.settings, "GARMIN_WEBHOOK_PATH_TOKEN", "hook-tok")
    process = AsyncMock(side_effect=[RuntimeError("db down"), {"saved": 1}])
    monkeypatch.setattr(sync_router.garmin_official_ingest, "process_notification", process)
    app.dependency_overrides[get_admin_db] = lambda: MagicMock()  # job inserts succeed (no dedupe key clash)
    body = b'{"activities": [{"userId": "g1"}]}'
    try:
        client = TestClient(app, raise_server_exceptions=False)
        first = client.post(_GARMIN_HOOK, content=body, headers=_JSON)
        assert redis.store == {}  # the run failed: not remembered as seen
        second = client.post(_GARMIN_HOOK, content=body, headers=_JSON)
    finally:
        app.dependency_overrides.clear()
    assert first.status_code == 200  # stored durably before the ack; the job is the retry
    assert second.status_code == 200
    assert process.await_count == 2
    assert f"garmin_webhook_seen:{hashlib.sha256(body).hexdigest()}" in redis.store


def test_garmin_webhook_dedupe_fails_open_without_redis(monkeypatch):
    from app.services import garmin_official_jobs

    monkeypatch.setattr(garmin_official_jobs, "get_redis", lambda: None)
    assert _run(garmin_official_jobs.webhook_body_done("abc")) is False
    broken = SimpleNamespace(exists=AsyncMock(side_effect=ConnectionError("down")))
    monkeypatch.setattr(garmin_official_jobs, "get_redis", lambda: broken)
    assert _run(garmin_official_jobs.webhook_body_done("abc")) is False


# ---------------------------------------------------------------------------
# Token key rotation (MultiFernet)


@pytest.fixture
def _fresh_fernet():
    token_crypto._fernet.cache_clear()
    yield
    token_crypto._fernet.cache_clear()


def test_rotation_old_key_still_decrypts_and_new_writes_use_primary(monkeypatch, _fresh_fernet):
    old_key, new_key = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    monkeypatch.setattr(settings, "OAUTH_TOKEN_ENCRYPTION_KEY", old_key)
    monkeypatch.setattr(settings, "OAUTH_TOKEN_ENCRYPTION_KEYS_OLD", None)
    legacy = token_crypto.encrypt_token("legacy-secret")

    monkeypatch.setattr(settings, "OAUTH_TOKEN_ENCRYPTION_KEY", new_key)
    monkeypatch.setattr(settings, "OAUTH_TOKEN_ENCRYPTION_KEYS_OLD", f" {Fernet.generate_key().decode()}, {old_key} ")
    token_crypto._fernet.cache_clear()
    assert token_crypto.decrypt_token(legacy) == "legacy-secret"
    assert token_crypto.decrypt_oauth_row({"access_token": legacy})["access_token"] == "legacy-secret"

    fresh = token_crypto.encrypt_token("new-secret")
    assert Fernet(new_key.encode()).decrypt(fresh.encode()).decode() == "new-secret"


def test_rotated_out_key_without_old_list_fails_closed(monkeypatch, _fresh_fernet):
    old_key = Fernet.generate_key().decode()
    monkeypatch.setattr(settings, "OAUTH_TOKEN_ENCRYPTION_KEY", old_key)
    monkeypatch.setattr(settings, "OAUTH_TOKEN_ENCRYPTION_KEYS_OLD", None)
    legacy = token_crypto.encrypt_token("legacy-secret")
    monkeypatch.setattr(settings, "OAUTH_TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    token_crypto._fernet.cache_clear()
    assert token_crypto.decrypt_oauth_row({"access_token": legacy})["access_token"] is None


def test_single_key_unchanged_when_no_old_keys(monkeypatch, _fresh_fernet):
    monkeypatch.setattr(settings, "OAUTH_TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "OAUTH_TOKEN_ENCRYPTION_KEYS_OLD", "")
    assert isinstance(token_crypto._fernet(), Fernet)


def test_invalid_old_key_is_skipped_but_flagged_for_startup(monkeypatch, _fresh_fernet):
    primary = Fernet.generate_key().decode()
    old = Fernet.generate_key().decode()
    monkeypatch.setattr(settings, "OAUTH_TOKEN_ENCRYPTION_KEY", primary)
    monkeypatch.setattr(settings, "OAUTH_TOKEN_ENCRYPTION_KEYS_OLD", f"not-a-key,{old}")
    # Encryption stays on (never plaintext) and the valid old key still decrypts.
    legacy = Fernet(old.encode()).encrypt(b"legacy").decode()
    assert token_crypto.decrypt_token(legacy) == "legacy"
    assert token_crypto.encrypt_token("x").startswith("gAAAAA")
    assert token_crypto.invalid_old_key_count() == 1


def test_production_startup_refuses_invalid_old_key(monkeypatch, _fresh_fernet):
    from app import main as main_mod

    monkeypatch.setattr(settings, "APP_ENV", "production")
    monkeypatch.setattr(settings, "TEST_ATHLETE_ID", None)
    monkeypatch.setattr(settings, "OAUTH_TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "OAUTH_TOKEN_ENCRYPTION_KEYS_OLD", "not-a-key")
    with pytest.raises(RuntimeError, match="OAUTH_TOKEN_ENCRYPTION_KEYS_OLD"):
        _run(main_mod.validate_production_config())
