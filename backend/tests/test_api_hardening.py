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
    assert _RATE_LIMIT_EXEMPT_WEBHOOKS == {"/v1/sync/garmin/webhook", "/v1/sync/whoop/webhook"}


def test_delete_sync_webhook_is_not_exempt_from_the_per_ip_limit(monkeypatch):
    """DELETE /v1/sync/webhook matched the old "/sync/*/webhook" exemption (provider =
    "webhook"), so unauthenticated callers could loop it without any limit."""
    monkeypatch.setattr(settings, "IP_RATE_LIMIT_RPM", 3)
    codes = [client.delete("/v1/sync/webhook").status_code for _ in range(5)]
    assert codes[:3] == [404, 404, 404]
    assert codes[3:] == [429, 429]


def test_provider_webhooks_stay_exempt(monkeypatch):
    monkeypatch.setattr(settings, "IP_RATE_LIMIT_RPM", 1)
    monkeypatch.setattr(sync_router.settings, "GARMIN_WEBHOOK_SECRET", None)
    codes = [client.post("/v1/sync/garmin/webhook", content=b"{}").status_code for _ in range(4)]
    assert 429 not in codes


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
