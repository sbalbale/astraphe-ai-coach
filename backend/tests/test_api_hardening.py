"""API hardening: rate-limit exemptions, generic {provider} routes, per-athlete limits
on connect / push-token routes, and the chat timezone clamp."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.dependencies import get_admin_db, get_current_athlete, get_user_db
from app.main import _RATE_LIMIT_EXEMPT_WEBHOOKS, app
from app.routers import sync as sync_router
from app.routers.coach import ChatMessage
from app.services import intervals_icu as intervals_icu_service

client = TestClient(app)


@pytest.fixture
def auth_calls():
    calls = []

    def athlete():
        calls.append(1)
        return "athlete-1"

    app.dependency_overrides[get_current_athlete] = athlete
    app.dependency_overrides[get_admin_db] = lambda: MagicMock()
    app.dependency_overrides[get_user_db] = lambda: MagicMock()
    yield calls
    app.dependency_overrides = {}


# --- 1. Per-IP limit: exact webhook exemptions, known providers only ---------------


def test_only_exact_webhook_paths_are_exempt():
    # Garmin's webhooks are path-token URLs with their own bucket (below), not exempt.
    assert _RATE_LIMIT_EXEMPT_WEBHOOKS == {"/v1/sync/whoop/webhook"}


def test_delete_sync_webhook_is_not_exempt_from_the_per_ip_limit(monkeypatch):
    """DELETE /v1/sync/webhook matched the old "/sync/*/webhook" exemption (provider =
    "webhook"), so unauthenticated callers could loop it without any limit."""
    monkeypatch.setattr(settings, "IP_RATE_LIMIT_RPM", 3)
    codes = [client.delete("/v1/sync/webhook").status_code for _ in range(5)]
    assert codes[:3] == [404, 404, 404]
    assert codes[3:] == [429, 429]


def test_provider_webhooks_stay_exempt(monkeypatch):
    monkeypatch.setattr(settings, "IP_RATE_LIMIT_RPM", 1)
    codes = [client.post("/v1/sync/whoop/webhook", content=b"{}").status_code for _ in range(4)]
    assert 429 not in codes


# --- Garmin webhooks: their own bucket, exact shape only ------------------------------

GARMIN_HOOK_PATHS = [
    "/v1/sync/garmin/webhook/tok-ABC_123",
    "/v1/sync/garmin/webhook/deregistrations/tok-ABC_123",
    "/v1/sync/garmin/webhook/user-permissions/tok-ABC_123",
]


@pytest.mark.parametrize("path", GARMIN_HOOK_PATHS)
def test_garmin_webhook_paths_match_the_garmin_bucket(path):
    from app.main import is_garmin_webhook_request

    assert is_garmin_webhook_request("POST", path)


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/v1/sync/garmin/webhook/tok"),
        ("DELETE", "/v1/sync/garmin/webhook/tok"),
        ("POST", "/v1/sync/garmin/webhook"),
        ("POST", "/v1/sync/garmin/webhook/"),
        ("POST", "/v1/sync/garmin/webhookX"),
        ("POST", "/v1/sync/garmin/webhookX/tok"),
        ("POST", "/v1/sync/garmin/webhook/tok/extra"),
        ("POST", "/v1/sync/garmin/webhook/tok/"),
        ("POST", "/v1/sync/garmin/webhook/deregistrations/tok/extra"),
        ("POST", "/v1/sync/garmin/webhook/other/tok"),
        ("POST", "/v1/sync/garmin/webhook/tok%2Fx"),
        ("POST", "/v1/sync/garmin/webhook/to k"),
        ("POST", "/x/v1/sync/garmin/webhook/tok"),
        ("POST", "/v1/sync/garmin/webhook/" + "a" * 257),
        ("POST", "/v1/sync/garmin"),
        ("POST", "/v1/sync/whoop/webhook/tok"),
    ],
)
def test_other_paths_do_not_match_the_garmin_bucket(method, path):
    from app.main import is_garmin_webhook_request

    assert not is_garmin_webhook_request(method, path)


def test_garmin_webhook_has_its_own_generous_bucket(monkeypatch):
    """Over the general per-IP limit, Garmin's webhook keeps working until its own
    bucket runs out (wrong token: 404, which still counts)."""
    monkeypatch.setattr(settings, "IP_RATE_LIMIT_RPM", 1)
    monkeypatch.setattr(settings, "GARMIN_WEBHOOK_RATE_LIMIT_RPM", 3)
    monkeypatch.setattr(sync_router.settings, "GARMIN_WEBHOOK_PATH_TOKEN", "the-right-token")
    codes = [client.post("/v1/sync/garmin/webhook/wrong-token", content=b"{}").status_code for _ in range(5)]
    assert codes == [404, 404, 404, 429, 429]


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/v1/sync/garmin/webhook/tok"),
        ("POST", "/v1/sync/garmin/webhookX"),
        ("POST", "/v1/sync/garmin/webhook/tok/extra"),
    ],
)
def test_garmin_lookalikes_use_the_general_bucket(monkeypatch, method, path):
    from app.main import IPRateLimitMiddleware
    import asyncio

    keys = []

    async def check(key, limit, window):
        keys.append((key, limit))
        return True

    monkeypatch.setattr(settings, "IP_RATE_LIMIT_RPM", 7)
    with patch("app.main._ip_rate_limiter.check", side_effect=check):
        mw = IPRateLimitMiddleware(app=MagicMock())
        request = MagicMock()
        request.url.path = path
        request.method = method
        request.client.host = "203.0.113.9"
        request.headers = {}
        assert asyncio.run(mw.dispatch(request, AsyncMock(return_value="ok"))) == "ok"
    assert keys and keys[0][1] == 7 and not str(keys[0][0]).startswith("garmin_webhook:")


@pytest.mark.parametrize("provider", ["webhook", "garmin2", "oauth", "WEBHOOK"])
def test_unknown_unlink_provider_is_404_before_auth(auth_calls, provider):
    res = client.delete(f"/v1/sync/{provider}")
    assert res.status_code == 404
    assert auth_calls == []  # no token verification (or GoTrue fallback) for made-up paths


@pytest.mark.parametrize("provider", ["intervals_icu", "webhook"])
def test_unknown_oauth_complete_provider_is_404_before_auth(auth_calls, provider):
    res = client.post(f"/v1/sync/oauth/{provider}/complete", json={"result": "x"})
    assert res.status_code == 404
    assert auth_calls == []


def test_known_unlink_provider_reaches_the_route(auth_calls):
    with patch("app.services.provider_purge.purge_provider_for_athlete") as purge:
        purge.return_value = MagicMock(as_dict=lambda: {})
        res = client.delete("/v1/sync/intervals_icu")
    assert res.status_code == 200
    assert auth_calls


# --- 3. Intervals.icu connect: per-athlete limit ------------------------------------


def test_intervals_icu_connect_is_rate_limited(auth_calls):
    body = {"intervals_athlete_id": "i123", "api_key": "k" * 20, "days": 30}
    with patch.object(intervals_icu_service, "verify_credentials", AsyncMock()) as verify, \
            patch.object(sync_router, "_schedule_intervals_backfill"):
        codes = [client.post("/v1/sync/intervals-icu/connect", json=body).status_code for _ in range(11)]
    assert codes[-1] == 429
    assert verify.await_count == codes.count(200) <= 10


# --- 5. ChatMessage timezone clamp --------------------------------------------------


@pytest.mark.parametrize("raw,expected", [(None, None), (-300, -300), (10_000, 840), (-10_000, -840)])
def test_chat_message_clamps_timezone_offset(raw, expected):
    assert ChatMessage(message="hi", timezone_offset_min=raw).timezone_offset_min == expected


# --- 8. Push token registration: per-athlete limit -----------------------------------


def test_push_token_registration_is_rate_limited(auth_calls):
    codes = [
        client.post("/v1/notifications/token", json={"token": f"device-token-{i}", "platform": "android"}).status_code
        for i in range(31)
    ]
    assert codes[:30] == [200] * 30
    assert codes[30] == 429
