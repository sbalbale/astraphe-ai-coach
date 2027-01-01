"""Garmin official-API cutover, routing edges: the Garmin OAuth callback's error
redirects, the data webhook path token in access logs, the token URL default and the
production startup guard against the unofficial password login."""
from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, settings
from app.core.log_config import redact_secret_path
from app.dependencies import get_admin_db
from app.main import app
from app.routers import sync as sync_router
from app.services import garmin_official
from app.services.oauth_state import sign_state

client = TestClient(app)
CALLBACK = "/v1/sync/oauth/garmin/callback"
WEB = "https://app.astrapheai.com/connected-apps"


@pytest.fixture(autouse=True)
def _reset():
    yield
    app.dependency_overrides = {}


def _state(web_return: str | None = None) -> str:
    return sign_state("ath-1", garmin_official.PROVIDER, web_return)


def _pkce_ok():
    return patch.object(garmin_official, "take_pkce", AsyncMock(return_value=("verifier", "2027-01-01T00:00:00+00:00")))


# --- OAuth callback errors -------------------------------------------------------------


def test_cancel_with_verified_state_deep_links_cancelled():
    with patch.object(garmin_official, "exchange_code", AsyncMock()) as exch:
        res = client.get(CALLBACK, params={"error": "access_denied", "state": _state()})
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/html")
    assert b"://connected?provider=garmin&amp;error=cancelled" in res.content
    assert b"Garmin connection cancelled" in res.content
    assert b"window.location.href" in res.content  # opens the app like a success
    exch.assert_not_awaited()


def test_cancel_with_web_return_redirects_to_the_web_page():
    res = client.get(CALLBACK, params={"error": "access_denied", "state": _state(WEB)}, follow_redirects=False)
    assert res.status_code in (302, 307)
    loc = urlparse(res.headers["location"])
    assert f"{loc.scheme}://{loc.netloc}{loc.path}" == WEB
    assert parse_qs(loc.query) == {"provider": ["garmin"], "error": ["cancelled"]}


def test_cancel_consumes_the_state(monkeypatch):
    from app.services import oauth_state

    class _Redis:
        def __init__(self):
            self.keys = set()

        async def set(self, key, value, nx=False, ex=None):
            if nx and key in self.keys:
                return None
            self.keys.add(key)
            return True

    redis = _Redis()
    monkeypatch.setattr(oauth_state, "get_redis", lambda: redis)
    state = _state()
    client.get(CALLBACK, params={"error": "access_denied", "state": state})
    with _pkce_ok(), patch.object(garmin_official, "exchange_code", AsyncMock()) as exch:
        res = client.get(CALLBACK, params={"code": "c", "state": state})
    assert res.status_code == 400 and b"error=expired" in res.content
    exch.assert_not_awaited()


def test_missing_code_without_error_is_a_cancel():
    res = client.get(CALLBACK, params={"state": _state()})
    assert b"error=cancelled" in res.content


def test_provider_error_other_than_denied_is_failed():
    res = client.get(CALLBACK, params={"error": "server_error", "state": _state()})
    assert b"error=failed" in res.content and b"Garmin connection failed" in res.content


def test_cancel_without_state_shows_a_page_with_links(monkeypatch):
    monkeypatch.setattr(settings, "WEB_APP_URL", "https://app.example.test")
    res = client.get(CALLBACK, params={"error": "access_denied"})
    assert res.status_code == 400
    assert b"Garmin connection cancelled" in res.content
    assert b"://connected?provider=garmin&amp;error=cancelled" in res.content
    assert b'href="https://app.example.test"' in res.content
    assert b"window.location.href" not in res.content


def test_forged_state_with_code_is_an_expired_page_without_exchange():
    with patch.object(garmin_official, "exchange_code", AsyncMock()) as exch:
        res = client.get(CALLBACK, params={"code": "c", "state": "forged.state"})
    assert res.status_code == 400
    assert b"This connect link has expired" in res.content and b"error=expired" in res.content
    exch.assert_not_awaited()


def test_missing_pkce_verifier_is_expired_not_json():
    with patch.object(garmin_official, "take_pkce", AsyncMock(side_effect=garmin_official.GarminPkceUnavailable("gone"))), \
            patch.object(garmin_official, "exchange_code", AsyncMock()) as exch:
        res = client.get(CALLBACK, params={"code": "c", "state": _state()})
    assert res.status_code == 200
    assert b"://connected?provider=garmin&amp;error=expired" in res.content
    exch.assert_not_awaited()


def test_missing_pkce_verifier_with_web_return_redirects_expired():
    with patch.object(garmin_official, "take_pkce", AsyncMock(side_effect=garmin_official.GarminPkceUnavailable("gone"))):
        res = client.get(CALLBACK, params={"code": "c", "state": _state(WEB)}, follow_redirects=False)
    assert res.status_code in (302, 307)
    assert parse_qs(urlparse(res.headers["location"]).query)["error"] == ["expired"]


def test_exchange_failure_is_failed():
    with _pkce_ok(), patch.object(
        garmin_official, "exchange_code", AsyncMock(side_effect=garmin_official.GarminOfficialError("400"))
    ):
        res = client.get(CALLBACK, params={"code": "c", "state": _state()})
    assert res.status_code == 200
    assert b"error=failed" in res.content and b"result=" not in res.content


def test_unexpected_error_with_web_return_redirects_failed():
    with _pkce_ok(), patch.object(garmin_official, "exchange_code", AsyncMock(side_effect=KeyError("x"))):
        res = client.get(CALLBACK, params={"code": "c", "state": _state(WEB)}, follow_redirects=False)
    assert res.status_code in (302, 307)
    assert parse_qs(urlparse(res.headers["location"]).query) == {"provider": ["garmin"], "error": ["failed"]}


def test_success_still_returns_a_result_code():
    with _pkce_ok(), \
            patch.object(garmin_official, "exchange_code", AsyncMock(return_value={"access_token": "AT", "refresh_token": "RT"})), \
            patch.object(garmin_official, "fetch_user_id", AsyncMock(return_value="gu-1")), \
            patch.object(garmin_official, "fetch_permissions", AsyncMock(return_value=["ACTIVITY_EXPORT"])):
        res = client.get(CALLBACK, params={"code": "c", "state": _state()})
    assert res.status_code == 200
    assert b"Garmin approved" in res.content and b"provider=garmin&amp;result=" in res.content
    assert b"error=" not in res.content


# --- access log redaction --------------------------------------------------------------


@pytest.mark.parametrize(
    "path,expected",
    [
        ("/v1/sync/garmin/webhook/s3cret", "/v1/sync/garmin/webhook/REDACTED"),
        ("/v1/sync/garmin/webhook/s3cret?x=1", "/v1/sync/garmin/webhook/REDACTED?x=1"),
        ("/v1/sync/garmin/webhook/deregistrations/s3cret", "/v1/sync/garmin/webhook/deregistrations/REDACTED"),
        ("/v1/sync/garmin/webhook/user-permissions/s3cret", "/v1/sync/garmin/webhook/user-permissions/REDACTED"),
        ("https://api.example.test/v1/sync/garmin/webhook/s3cret", "https://api.example.test/v1/sync/garmin/webhook/REDACTED"),
        # No token segment: nothing to hide, and route names stay readable.
        ("/v1/sync/garmin/webhook", "/v1/sync/garmin/webhook"),
        ("/v1/sync/garmin/webhook/deregistrations", "/v1/sync/garmin/webhook/deregistrations"),
        ("/v1/sync/garmin/connection", "/v1/sync/garmin/connection"),
    ],
)
def test_garmin_webhook_tokens_are_redacted(path, expected):
    assert redact_secret_path(path) == expected


def test_access_log_redacts_garmin_data_token(monkeypatch, caplog):
    monkeypatch.setattr(settings, "GARMIN_WEBHOOK_PATH_TOKEN", "data-path-s3cret")
    monkeypatch.setattr(sync_router, "get_redis", lambda: None)
    app.dependency_overrides[get_admin_db] = lambda: MagicMock()
    with caplog.at_level(logging.DEBUG, logger="app.access"), \
            patch.object(sync_router.garmin_official_ingest, "process_notification", AsyncMock()):
        client.post("/v1/sync/garmin/webhook/data-path-s3cret", json={"activities": [{"userId": "g"}]})
        client.post("/v1/sync/garmin/webhook/wrong-guess", json={})
    records = [r for r in caplog.records if r.name.startswith("app.")]
    text = "\n".join(r.getMessage() + str(getattr(r, "path", "")) + str(getattr(r, "route", "")) for r in records)
    assert "data-path-s3cret" not in text and "wrong-guess" not in text
    assert "/sync/garmin/webhook/REDACTED" in text


# --- config ----------------------------------------------------------------------------


def test_token_url_default_is_garmins_pkce_endpoint():
    assert Settings.model_fields["GARMIN_OAUTH2_TOKEN_URL"].default == (
        "https://diauth.garmin.com/di-oauth2-service/oauth/token"
    )


# --- startup guard ---------------------------------------------------------------------


def _production(monkeypatch, *, credential: bool, key: str | None, secret: str | None):
    monkeypatch.setattr(settings, "APP_ENV", "production")
    monkeypatch.setattr(settings, "GARMIN_CREDENTIAL_LOGIN_ENABLED", credential)
    monkeypatch.setattr(settings, "GARMIN_CONSUMER_KEY", key)
    monkeypatch.setattr(settings, "GARMIN_CONSUMER_SECRET", secret)


def test_production_refuses_credential_login_alongside_official_api(monkeypatch):
    from app.main import garmin_credential_login_conflict, validate_production_config

    _production(monkeypatch, credential=True, key="k", secret="s")
    with pytest.raises(RuntimeError, match="GARMIN_CREDENTIAL_LOGIN_ENABLED"):
        garmin_credential_login_conflict()
    # Wired into the startup validation: stub the checks that run before it.
    monkeypatch.setattr(settings, "TEST_ATHLETE_ID", None)
    with patch("app.services.token_crypto._fernet", return_value=object()), \
            patch("app.services.token_crypto.invalid_old_key_count", return_value=0), \
            pytest.raises(RuntimeError, match="GARMIN_CREDENTIAL_LOGIN_ENABLED"):
        asyncio.run(validate_production_config())


@pytest.mark.parametrize(
    "env,credential,key,secret",
    [
        ("production", False, "k", "s"),  # official only
        ("production", True, None, None),  # self-hoster: password login only
        ("production", True, "k", ""),  # official not fully configured
        ("development", True, "k", "s"),  # outside production
    ],
)
def test_startup_guard_allows_other_combinations(monkeypatch, env, credential, key, secret):
    from app.main import garmin_credential_login_conflict

    _production(monkeypatch, credential=credential, key=key, secret=secret)
    monkeypatch.setattr(settings, "APP_ENV", env)
    garmin_credential_login_conflict()
