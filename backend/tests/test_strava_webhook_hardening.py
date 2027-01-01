"""Strava webhook hardening: path secret, constant-time checks, rate limit, dedupe, redaction."""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.dependencies import get_admin_db
from app.main import app
from app.routers import sync as sync_router
from app.services import strava_webhook_sub as sub

LEGACY_URL = "/v1/sync/strava/webhook"
PATH_SECRET = "s3cret-path-Segment_0123456789abcdef"
SECRET_URL = f"{LEGACY_URL}/{PATH_SECRET}"
SUB_ID = 4242
OWNER_ROW = {"athlete_id": "athlete-uuid-1"}


class _OAuthTokenQuery:
    def __init__(self, row):
        self._row = row

    def select(self, *_a, **_k):
        return self

    def eq(self, *_a, **_k):
        return self

    def maybe_single(self):
        return self

    def execute(self):
        return SimpleNamespace(data=self._row)


class _FakeAdminDb:
    def __init__(self, row):
        self.row = row
        self.lookups = 0

    def table(self, name):
        assert name == "oauth_tokens", name
        self.lookups += 1
        return _OAuthTokenQuery(self.row)


class _FakeRedis:
    def __init__(self, fail: bool = False):
        self.store: dict[str, str] = {}
        self.fail = fail
        self.set_calls: list[tuple] = []

    async def set(self, key, value, nx=False, ex=None):
        if self.fail:
            raise ConnectionError("redis down")
        self.set_calls.append((key, nx, ex))
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    async def delete(self, key):
        self.store.pop(key, None)


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(settings, "STRAVA_WEBHOOK_SUBSCRIPTION_ID", SUB_ID)
    monkeypatch.setattr(settings, "STRAVA_WEBHOOK_PATH_SECRET", PATH_SECRET)
    monkeypatch.setattr(settings, "STRAVA_WEBHOOK_VERIFY_TOKEN", "verify-token")
    monkeypatch.setattr(settings, "STRAVA_WEBHOOK_DEDUPE_SECONDS", 30)
    yield
    app.dependency_overrides.pop(get_admin_db, None)


@pytest.fixture
def no_redis(monkeypatch):
    monkeypatch.setattr("app.core.redis.get_redis", lambda: None)


def _client(db) -> TestClient:
    app.dependency_overrides[get_admin_db] = lambda: db
    return TestClient(app)


def _event(**over):
    payload = {
        "subscription_id": SUB_ID,
        "aspect_type": "create",
        "object_type": "activity",
        "object_id": 456,
        "owner_id": 111,
    }
    payload.update(over)
    return payload


# --- path secret -----------------------------------------------------------------------------


def test_right_path_secret_queues_ingest(no_redis):
    db = _FakeAdminDb(OWNER_ROW)
    with patch.object(sync_router.strava_service, "ingest_strava_activity", new_callable=AsyncMock) as ingest:
        with _client(db) as client:
            resp = client.post(SECRET_URL, json=_event())
    assert resp.status_code == 200
    ingest.assert_called_once()


@pytest.mark.parametrize("path", [f"{LEGACY_URL}/wrong", f"{LEGACY_URL}/{PATH_SECRET}x", LEGACY_URL])
def test_wrong_or_missing_path_secret_404s_without_db(no_redis, path):
    db = _FakeAdminDb(OWNER_ROW)
    # The secret check runs as a route dependency, before get_admin_db is even resolved.
    app.dependency_overrides[get_admin_db] = lambda: pytest.fail("get_admin_db resolved before secret check")
    with patch.object(sync_router.strava_service, "ingest_strava_activity", new_callable=AsyncMock) as ingest:
        with TestClient(app) as client:
            resp = client.post(path, json=_event())
            verify = client.get(
                path, params={"hub.mode": "subscribe", "hub.verify_token": "verify-token", "hub.challenge": "c"}
            )
    assert resp.status_code == 404
    assert verify.status_code == 404
    ingest.assert_not_called()
    assert db.lookups == 0


def test_verify_on_secret_path(no_redis):
    with _client(_FakeAdminDb(None)) as client:
        ok = client.get(
            SECRET_URL, params={"hub.mode": "subscribe", "hub.verify_token": "verify-token", "hub.challenge": "c"}
        )
        bad = client.get(SECRET_URL, params={"hub.mode": "subscribe", "hub.verify_token": "nope", "hub.challenge": "c"})
    assert ok.status_code == 200 and ok.json() == {"hub.challenge": "c"}
    assert bad.status_code == 403


def test_legacy_route_works_only_while_secret_unset(monkeypatch, no_redis):
    monkeypatch.setattr(settings, "STRAVA_WEBHOOK_PATH_SECRET", "")
    db = _FakeAdminDb(OWNER_ROW)
    with patch.object(sync_router.strava_service, "ingest_strava_activity", new_callable=AsyncMock) as ingest:
        with _client(db) as client:
            legacy = client.post(LEGACY_URL, json=_event())
            # With no secret configured, a secret-looking path is not a valid route.
            other = client.post(f"{LEGACY_URL}/anything", json=_event())
    assert legacy.status_code == 200
    assert other.status_code == 404
    ingest.assert_called_once()


def test_startup_warns_when_path_secret_unset(monkeypatch, caplog):
    monkeypatch.setattr(settings, "STRAVA_WEBHOOK_PATH_SECRET", "")
    with caplog.at_level(logging.WARNING):
        with TestClient(app):
            pass
    assert any("STRAVA_WEBHOOK_PATH_SECRET is unset" in r.getMessage() for r in caplog.records)


def test_path_secret_compared_in_constant_time(no_redis):
    calls = []
    real = sync_router.hmac.compare_digest

    def spy(a, b):
        calls.append((a, b))
        return real(a, b)

    with patch.object(sync_router.hmac, "compare_digest", side_effect=spy):
        with _client(_FakeAdminDb(None)) as client:
            client.post(f"{LEGACY_URL}/guess", json=_event())
    assert (b"guess", PATH_SECRET.encode()) in calls


def test_access_log_redacts_path_secret(no_redis, caplog):
    with caplog.at_level(logging.DEBUG, logger="app.access"):
        with _client(_FakeAdminDb(None)) as client:
            client.post(SECRET_URL, json=_event())
            client.post(f"{LEGACY_URL}/wrong-guess", json=_event())
    # Only the app's own records (the TestClient's httpx logger sees the real URL).
    records = [r for r in caplog.records if r.name.startswith("app.")]
    text = "\n".join(r.getMessage() + str(getattr(r, "path", "")) + str(getattr(r, "route", "")) for r in records)
    assert PATH_SECRET not in text
    assert "wrong-guess" not in text
    assert "/sync/strava/webhook/REDACTED" in text


# --- subscription id -------------------------------------------------------------------------


@pytest.mark.parametrize("given", [SUB_ID + 1, None, "abc", True])
def test_wrong_subscription_id_dropped_before_db(no_redis, given):
    db = _FakeAdminDb(OWNER_ROW)
    with patch.object(sync_router.strava_service, "ingest_strava_activity", new_callable=AsyncMock) as ingest:
        with _client(db) as client:
            resp = client.post(SECRET_URL, json=_event(subscription_id=given))
    assert resp.status_code == 200
    ingest.assert_not_called()
    assert db.lookups == 0


def test_subscription_id_compared_in_constant_time(no_redis):
    calls = []
    real = sync_router.hmac.compare_digest

    def spy(a, b):
        calls.append((a, b))
        return real(a, b)

    with patch.object(sync_router.hmac, "compare_digest", side_effect=spy):
        with _client(_FakeAdminDb(None)) as client:
            client.post(SECRET_URL, json=_event(subscription_id=SUB_ID + 1))
    assert (str(SUB_ID + 1).encode(), str(SUB_ID).encode()) in calls


def test_non_object_json_dropped(no_redis):
    db = _FakeAdminDb(OWNER_ROW)
    with _client(db) as client:
        resp = client.post(SECRET_URL, json=[1, 2, 3])
    assert resp.status_code == 200
    assert db.lookups == 0


# --- verify token (L3) -----------------------------------------------------------------------


def test_empty_configured_verify_token_rejects_empty_token(monkeypatch, no_redis):
    monkeypatch.setattr(settings, "STRAVA_WEBHOOK_VERIFY_TOKEN", "")
    with _client(_FakeAdminDb(None)) as client:
        empty = client.get(SECRET_URL, params={"hub.mode": "subscribe", "hub.verify_token": "", "hub.challenge": "c"})
        missing = client.get(SECRET_URL, params={"hub.mode": "subscribe", "hub.challenge": "c"})
    assert empty.status_code == 403
    assert missing.status_code == 403


def test_verify_token_compared_in_constant_time(no_redis):
    calls = []
    real = sync_router.hmac.compare_digest

    def spy(a, b):
        calls.append((a, b))
        return real(a, b)

    with patch.object(sync_router.hmac, "compare_digest", side_effect=spy):
        with _client(_FakeAdminDb(None)) as client:
            client.get(SECRET_URL, params={"hub.mode": "subscribe", "hub.verify_token": "nope", "hub.challenge": "c"})
    assert (b"nope", b"verify-token") in calls


# --- rate limit ------------------------------------------------------------------------------


def test_strava_webhook_has_its_own_rate_limit(monkeypatch, no_redis):
    monkeypatch.setattr(settings, "STRAVA_WEBHOOK_RATE_LIMIT_RPM", 2)
    monkeypatch.setattr(settings, "IP_RATE_LIMIT_RPM", 1000)
    with _client(_FakeAdminDb(None)) as client:
        codes = [client.post(f"{LEGACY_URL}/wrong", json=_event()).status_code for _ in range(3)]
    assert codes == [404, 404, 429]


def test_other_provider_webhooks_still_exempt(monkeypatch):
    from app.main import IPRateLimitMiddleware

    monkeypatch.setattr(settings, "IP_RATE_LIMIT_RPM", 0)
    with patch("app.main._ip_rate_limiter.check", new_callable=AsyncMock, return_value=False) as check:
        mw = IPRateLimitMiddleware(app=MagicMock())
        request = MagicMock()
        request.url.path = "/v1/sync/whoop/webhook"
        request.method = "POST"
        call_next = AsyncMock(return_value="ok")
        import asyncio

        assert asyncio.run(mw.dispatch(request, call_next)) == "ok"
    check.assert_not_called()


# --- dedupe ----------------------------------------------------------------------------------


def test_duplicate_events_processed_once(monkeypatch):
    redis = _FakeRedis()
    monkeypatch.setattr("app.core.redis.get_redis", lambda: redis)
    db = _FakeAdminDb(OWNER_ROW)
    with patch.object(sync_router.strava_service, "ingest_strava_activity", new_callable=AsyncMock) as ingest:
        with _client(db) as client:
            for _ in range(3):
                assert client.post(SECRET_URL, json=_event()).status_code == 200
            # A different aspect for the same activity is a distinct event.
            assert client.post(SECRET_URL, json=_event(aspect_type="update")).status_code == 200
    assert ingest.call_count == 2
    assert db.lookups == 2
    assert redis.set_calls[0] == ("strava_wh:111:456:create", True, 30)


def test_distinct_updates_to_one_activity_are_both_processed(monkeypatch):
    redis = _FakeRedis()
    monkeypatch.setattr("app.core.redis.get_redis", lambda: redis)
    db = _FakeAdminDb(OWNER_ROW)
    rename = _event(aspect_type="update", updates={"title": "Morning run"})
    private = _event(aspect_type="update", updates={"private": "true"})
    with patch.object(sync_router.strava_service, "ingest_strava_activity", new_callable=AsyncMock) as ingest:
        with _client(db) as client:
            for payload in (rename, private, private):
                assert client.post(SECRET_URL, json=payload).status_code == 200
    # The replayed "private" update is dropped; the two real edits both ingest.
    assert ingest.call_count == 2


def test_dedupe_marker_cleared_on_any_processing_error(monkeypatch):
    redis = _FakeRedis()
    monkeypatch.setattr("app.core.redis.get_redis", lambda: redis)
    db = _FakeAdminDb({"no_athlete_id": True})  # owner_token.data["athlete_id"] -> KeyError
    app.dependency_overrides[get_admin_db] = lambda: db
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.post(SECRET_URL, json=_event())
    assert resp.status_code == 500
    assert redis.store == {}


def test_dedupe_fails_open_when_redis_errors(monkeypatch):
    monkeypatch.setattr("app.core.redis.get_redis", lambda: _FakeRedis(fail=True))
    db = _FakeAdminDb(OWNER_ROW)
    with patch.object(sync_router.strava_service, "ingest_strava_activity", new_callable=AsyncMock) as ingest:
        with _client(db) as client:
            for _ in range(2):
                assert client.post(SECRET_URL, json=_event()).status_code == 200
    assert ingest.call_count == 2


def test_dedupe_marker_cleared_when_db_lookup_fails(monkeypatch):
    redis = _FakeRedis()
    monkeypatch.setattr("app.core.redis.get_redis", lambda: redis)
    with patch.object(sync_router, "_lookup_strava_owner_token", new_callable=AsyncMock, side_effect=RuntimeError("x")):
        with _client(_FakeAdminDb(OWNER_ROW)) as client:
            resp = client.post(SECRET_URL, json=_event())
    assert resp.status_code == 500
    # Strava's retry must not be swallowed as a duplicate.
    assert redis.store == {}


# --- subscription helper redaction (L4) ------------------------------------------------------


def test_fetch_push_subscriptions_error_has_only_status(monkeypatch):
    monkeypatch.setattr(settings, "STRAVA_CLIENT_ID", "cid")
    monkeypatch.setattr(settings, "STRAVA_CLIENT_SECRET", "very-secret-client")
    request = httpx.Request("GET", f"{sub.STRAVA_PUSH_SUBS_URL}?client_id=cid&client_secret=very-secret-client")
    response = httpx.Response(401, request=request)
    with patch.object(sub.httpx, "get", return_value=response):
        with pytest.raises(sub.StravaSubscriptionError) as exc:
            sub.fetch_push_subscriptions()
    assert exc.value.status_code == 401
    assert "very-secret-client" not in str(exc.value)
    assert "strava.com" not in str(exc.value)
    assert exc.value.__cause__ is None and exc.value.__suppress_context__


def test_fetch_push_subscriptions_transport_error_redacted(monkeypatch):
    monkeypatch.setattr(settings, "STRAVA_CLIENT_ID", "cid")
    monkeypatch.setattr(settings, "STRAVA_CLIENT_SECRET", "very-secret-client")
    request = httpx.Request("GET", f"{sub.STRAVA_PUSH_SUBS_URL}?client_secret=very-secret-client")
    with patch.object(sub.httpx, "get", side_effect=httpx.ConnectError("boom", request=request)):
        with pytest.raises(sub.StravaSubscriptionError) as exc:
            sub.fetch_push_subscriptions()
    assert exc.value.status_code is None
    assert "very-secret-client" not in str(exc.value)


def test_subscription_check_logs_and_returns_only_status(monkeypatch, caplog):
    monkeypatch.setattr(settings, "APP_BASE_URL", "https://api.example.test")
    monkeypatch.setattr(settings, "STRAVA_CLIENT_ID", "cid")
    monkeypatch.setattr(settings, "STRAVA_CLIENT_SECRET", "very-secret-client")
    request = httpx.Request("GET", f"{sub.STRAVA_PUSH_SUBS_URL}?client_secret=very-secret-client")
    with patch.object(sub.httpx, "get", return_value=httpx.Response(500, request=request)):
        with caplog.at_level(logging.DEBUG):
            ok, detail = sub.subscription_matches_app_base()
    assert ok is True
    assert "status 500" in detail
    logged = "\n".join(r.getMessage() + (r.exc_text or "") for r in caplog.records)
    for text in (detail, logged):
        assert "very-secret-client" not in text
        assert "strava.com" not in text


def test_expected_callback_url_includes_secret_but_detail_redacts_it(monkeypatch):
    monkeypatch.setattr(settings, "APP_BASE_URL", "https://api.example.test")
    monkeypatch.setattr(settings, "API_PREFIX", "/v1")
    assert sub.expected_callback_url() == f"https://api.example.test/v1/sync/strava/webhook/{PATH_SECRET}"

    with patch.object(sub, "fetch_push_subscriptions", return_value=[
        {"id": 7, "callback_url": "https://api.example.test/v1/sync/strava/webhook/old-secret"},
    ]):
        ok, detail = sub.subscription_matches_app_base()
    assert ok is False
    assert PATH_SECRET not in detail
    assert "old-secret" not in detail
    assert "<STRAVA_WEBHOOK_PATH_SECRET>" in detail
    assert "/sync/strava/webhook/<redacted>" in detail

    with patch.object(sub, "fetch_push_subscriptions", return_value=[
        {"id": 8, "callback_url": sub.expected_callback_url()},
    ]):
        ok, detail = sub.subscription_matches_app_base()
    assert ok is True and "id=8" in detail


def test_redact_callback_url_only_touches_the_secret_segment(monkeypatch):
    monkeypatch.setattr(settings, "STRAVA_WEBHOOK_PATH_SECRET", "api")
    assert (
        sub.redact_callback_url("https://api.example.test/v1/sync/strava/webhook/api")
        == "https://api.example.test/v1/sync/strava/webhook/<STRAVA_WEBHOOK_PATH_SECRET>"
    )
    assert sub.redact_callback_url("https://h/v1/sync/strava/webhook") == "https://h/v1/sync/strava/webhook"
    assert sub.redact_callback_url("https://h/v1/sync/strava/webhook/other?x=1") == (
        "https://h/v1/sync/strava/webhook/<redacted>?x=1"
    )


def test_tracing_redacts_secret_path_segment():
    from app.core import tracing

    out = tracing.redact_url(f"https://api.example.test{SECRET_URL}?code=abc")
    assert PATH_SECRET not in out
    assert "/sync/strava/webhook/REDACTED" in out
    assert "abc" not in out
    assert tracing.redact_url(SECRET_URL) == f"{LEGACY_URL}/REDACTED"
    assert "url.path" in tracing._URL_ATTRS


def _load_register_script():
    import importlib.util
    import pathlib

    path = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "register_strava_webhook.py"
    spec = importlib.util.spec_from_file_location("register_strava_webhook_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # no .env read or network at import
    return module


def test_register_script_redacts_secret_segment():
    shown = _load_register_script().shown
    assert shown("https://api.x/v1/sync/strava/webhook/api", "api") == (
        "https://api.x/v1/sync/strava/webhook/<STRAVA_WEBHOOK_PATH_SECRET>"
    )
    assert shown("https://h/v1/sync/strava/webhook/old", "new") == "https://h/v1/sync/strava/webhook/<redacted>"


NEW_CB = f"https://api.example.test{SECRET_URL}"
OLD_CB = "https://api.example.test/v1/sync/strava/webhook"
CLIENT_SECRET = "client-secret-value"


class _FakeStrava:
    """Stands in for httpx.Client against Strava's push_subscriptions API (no network)."""

    def __init__(self, register_statuses, delete_status=204):
        self.register_statuses = list(register_statuses)
        self.delete_status = delete_status
        self.deleted: list[str] = []
        self.registered: list[str] = []

    def delete(self, url, params=None):
        self.deleted.append(url)
        return httpx.Response(self.delete_status, request=httpx.Request("DELETE", url))

    def post(self, url, data=None):
        self.registered.append(data["callback_url"])
        status = self.register_statuses.pop(0)
        if isinstance(status, Exception):
            raise status
        body = {"id": 900 + len(self.registered)} if status < 400 else {"message": "Bad Request"}
        return httpx.Response(status, json=body, request=httpx.Request("POST", url))


def _replace(fake, capsys):
    script = _load_register_script()
    subs = [{"id": 77, "callback_url": OLD_CB}]
    try:
        result = script.replace_subscription(fake, subs, NEW_CB, "cid", CLIENT_SECRET, "verify-token", PATH_SECRET)
        code = 0
    except SystemExit as e:
        result, code = None, e.code
    out = capsys.readouterr()
    text = out.out + out.err
    assert PATH_SECRET not in text
    assert CLIENT_SECRET not in text
    return result, code, text


def test_replace_subscription_happy_path(capsys):
    fake = _FakeStrava([201])
    new_id, code, _ = _replace(fake, capsys)
    assert code == 0 and new_id == 901
    assert fake.registered == [NEW_CB]
    assert fake.deleted[0].endswith("/77")


def test_replace_subscription_restores_old_callback_when_register_fails(capsys):
    fake = _FakeStrava([400, 201])
    new_id, code, text = _replace(fake, capsys)
    assert code == 1 and new_id is None
    assert fake.registered == [NEW_CB, OLD_CB]
    assert "STATE: restored the old subscription (id=902)" in text
    assert "The new callback is NOT registered" in text


def test_replace_subscription_transport_error_then_restore(capsys):
    fake = _FakeStrava([httpx.ConnectError("boom"), 201])
    _, code, text = _replace(fake, capsys)
    assert code == 1
    assert fake.registered == [NEW_CB, OLD_CB]
    assert "Register failed: status ConnectError" in text
    assert "STATE: restored the old subscription" in text


def test_replace_subscription_reports_nothing_registered_when_restore_fails(capsys):
    fake = _FakeStrava([500, 400])
    _, code, text = _replace(fake, capsys)
    assert code == 1
    assert fake.registered == [NEW_CB, OLD_CB]
    assert "Restore failed: status 400" in text
    assert "STATE: NO Strava subscription is registered" in text
    assert "re-run" in text


def test_replace_subscription_no_restore_when_delete_failed(capsys):
    fake = _FakeStrava([400], delete_status=500)
    _, code, text = _replace(fake, capsys)
    assert code == 1
    assert fake.registered == [NEW_CB]  # old one still exists; nothing to restore
    assert "still registered" in text


def test_startup_warns_when_path_secret_short(monkeypatch, caplog):
    monkeypatch.setattr(settings, "STRAVA_WEBHOOK_PATH_SECRET", "short-secret")
    with caplog.at_level(logging.WARNING):
        with TestClient(app):
            pass
    msgs = [r.getMessage() for r in caplog.records]
    assert any("STRAVA_WEBHOOK_PATH_SECRET is short (12 chars)" in m for m in msgs)
    assert not any("short-secret" in m for m in msgs)


@pytest.fixture(autouse=True)
def _strava_enabled(monkeypatch):
    """These tests cover the integration itself; it is off by default (STRAVA_ENABLED)."""
    from app.config import settings as _settings

    monkeypatch.setattr(_settings, "STRAVA_ENABLED", True)
