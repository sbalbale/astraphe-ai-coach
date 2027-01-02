from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from fastapi.testclient import TestClient

from app.dependencies import get_admin_db, get_current_athlete, get_user_db, get_user_config, UserConfig
from app.main import app
from app.routers import sync as sync_router
from app.services.oauth_state import sign_state, verify_state
from urllib.parse import parse_qs, urlparse
from app.services import strava as strava_service
from app.services import whoop as whoop_service
from app.services import intervals_icu as intervals_icu_service


def _run_async(coro):
    return asyncio.run(coro)


def _override(athlete_id="athlete-1", user_db=None, admin_db=None, is_admin=False):
    app.dependency_overrides[get_current_athlete] = lambda: athlete_id
    app.dependency_overrides[get_user_config] = lambda: UserConfig(
        user_id="u-1", tier="premium", gemini_model="m", gemini_analysis_model="m",
        rate_limit_rpm=100, rate_limit_rph=100, is_admin=is_admin,
    )
    if user_db is not None:
        app.dependency_overrides[get_user_db] = lambda: user_db
    if admin_db is not None:
        app.dependency_overrides[get_admin_db] = lambda: admin_db


def _teardown():
    app.dependency_overrides = {}


client = TestClient(app)


@pytest.fixture(autouse=True)
def _strava_subscription_id(monkeypatch):
    monkeypatch.setattr(sync_router.settings, "STRAVA_WEBHOOK_SUBSCRIPTION_ID", 4242)


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_safe_web_return_allows_allowlisted_host():
    url = "https://app.astrapheai.com/x"
    assert sync_router._safe_web_return(url) == url


def test_safe_web_return_rejects_unlisted_subdomain():
    assert sync_router._safe_web_return("https://staging.astrapheai.com/x") is None


def test_safe_web_return_allows_configured_extra_host(monkeypatch):
    monkeypatch.setattr(
        sync_router.settings, "OAUTH_RETURN_HOSTS", "app.astrapheai.com, Staging.AstrapheAI.com"
    )
    url = "https://staging.astrapheai.com/x"
    assert sync_router._safe_web_return(url) == url
    assert sync_router._safe_web_return("https://astrapheai.com/x") is None


def test_safe_web_return_rejects_unknown_host():
    assert sync_router._safe_web_return("https://evil.com/x") is None


def test_safe_web_return_none_or_empty():
    assert sync_router._safe_web_return(None) is None
    assert sync_router._safe_web_return("") is None


def test_safe_web_return_malformed_url_swallows_exception():
    assert sync_router._safe_web_return("http://[") is None


def test_get_clean_redirect_url():
    assert sync_router.get_clean_redirect_url().endswith("/v1/sync/oauth/whoop/callback")


def test_get_clean_strava_redirect_url():
    assert sync_router.get_clean_strava_redirect_url().endswith("/v1/sync/oauth/strava/callback")


def test_oauth_state_without_web_return():
    parsed = verify_state(sync_router._oauth_state("ath-1", None, "whoop"), "whoop")
    assert parsed.athlete_id == "ath-1" and parsed.web_return is None


def test_oauth_state_with_safe_web_return():
    state = sync_router._oauth_state("ath-1", "https://app.astrapheai.com/x", "strava")
    assert verify_state(state, "strava").web_return == "https://app.astrapheai.com/x"


def test_oauth_state_with_unsafe_web_return_omits_it():
    state = sync_router._oauth_state("ath-1", "https://evil.com/x", "whoop")
    assert verify_state(state, "whoop").web_return is None


def test_oauth_callback_rejects_raw_athlete_id_state():
    # The old format (raw athlete id) must no longer attach tokens to anyone.
    admin_db = MagicMock()
    app.dependency_overrides[get_admin_db] = lambda: admin_db
    try:
        with patch.object(strava_service, "exchange_oauth_code", AsyncMock()) as exch:
            res = client.get("/v1/sync/oauth/strava/callback", params={"code": "abc", "state": "ath-1"})
        assert res.status_code == 400
        exch.assert_not_awaited()
        admin_db.table.assert_not_called()
    finally:
        _teardown()


def _result_code(res) -> str:
    """The one-time result code from a callback response (redirect or deep-link page)."""
    import re

    text = res.headers.get("location") or res.text
    m = re.search(r"result=([A-Za-z0-9_\-]+)", text)
    assert m, text[:300]
    return m.group(1)


def test_whoop_callback_then_complete_upserts_on_athlete_and_provider():
    admin_db = MagicMock()
    _override(athlete_id="ath-1", admin_db=admin_db)
    try:
        with patch.object(
            whoop_service, "exchange_oauth_code", AsyncMock(return_value={"access_token": "tok", "refresh_token": "r"})
        ), patch.object(whoop_service, "fetch_profile", AsyncMock(return_value={"user_id": "wu-1"})), patch.object(
            sync_router, "backfill_historical_data", AsyncMock()
        ) as backfill:
            res = client.get("/v1/sync/oauth/whoop/callback", params={"code": "abc", "state": sign_state("ath-1", "whoop")})
            # The callback links nothing by itself.
            admin_db.table.assert_not_called()
            done = client.post("/v1/sync/oauth/whoop/complete", json={"result": _result_code(res)})
        assert done.status_code == 200 and done.json() == {"status": "success", "provider": "whoop"}
        upsert = admin_db.table.return_value.upsert
        assert upsert.call_args.kwargs.get("on_conflict") == "athlete_id,provider"
        row = upsert.call_args.args[0]
        assert row["athlete_id"] == "ath-1" and row["external_user_id"] == "wu-1"
        backfill.assert_awaited_once()
    finally:
        _teardown()


def test_oauth_complete_rejects_a_different_athlete():
    """Connect-CSRF: a consent link started by athlete A, approved and returned in
    athlete B's signed-in app, must not link B's provider account to A (or to B)."""
    admin_db = MagicMock()
    _override(athlete_id="attacker", admin_db=admin_db)
    try:
        with patch.object(
            strava_service,
            "exchange_oauth_code",
            AsyncMock(return_value={"access_token": "victim-tok", "refresh_token": "r", "athlete": {"id": 777}}),
        ), patch.object(strava_service, "strava_oauth_expires_at_iso", return_value=None), patch.object(
            sync_router, "strava_backfill", AsyncMock()
        ) as backfill:
            res = client.get(
                "/v1/sync/oauth/strava/callback", params={"code": "abc", "state": sign_state("attacker", "strava")}
            )
            code = _result_code(res)
            app.dependency_overrides[get_current_athlete] = lambda: "victim"
            denied = client.post("/v1/sync/oauth/strava/complete", json={"result": code})
            assert denied.status_code == 403
            # Single use: after the mismatch, the starter can't redeem it either.
            app.dependency_overrides[get_current_athlete] = lambda: "attacker"
            again = client.post("/v1/sync/oauth/strava/complete", json={"result": code})
            assert again.status_code == 400
        admin_db.table.assert_not_called()
        backfill.assert_not_awaited()
    finally:
        _teardown()


def test_oauth_complete_rejects_unknown_code_and_wrong_provider():
    admin_db = MagicMock()
    _override(athlete_id="ath-1", admin_db=admin_db)
    try:
        assert client.post("/v1/sync/oauth/strava/complete", json={"result": "nope-nope-nope"}).status_code == 400
        # Garmin has its own /oauth/garmin/complete (garmin_sync.py); other providers 404.
        assert client.post("/v1/sync/oauth/garmin/complete", json={"result": "nope-nope-nope"}).status_code == 400
        assert client.post("/v1/sync/oauth/intervals_icu/complete", json={"result": "nope-nope-nope"}).status_code == 404
        with patch.object(
            whoop_service, "exchange_oauth_code", AsyncMock(return_value={"access_token": "tok"})
        ), patch.object(whoop_service, "fetch_profile", AsyncMock(return_value={"user_id": "wu-1"})):
            res = client.get("/v1/sync/oauth/whoop/callback", params={"code": "abc", "state": sign_state("ath-1", "whoop")})
        # A WHOOP code can't complete a Strava link.
        assert client.post("/v1/sync/oauth/strava/complete", json={"result": _result_code(res)}).status_code == 400
        admin_db.table.assert_not_called()
    finally:
        _teardown()


def test_oauth_complete_requires_auth():
    res = client.post("/v1/sync/oauth/whoop/complete", json={"result": "abcdefghijkl"})
    assert res.status_code in (401, 403)


def test_oauth_complete_already_linked_elsewhere_is_409():
    admin_db = MagicMock()
    admin_db.table.return_value.upsert.return_value.execute.side_effect = RuntimeError(
        'duplicate key value violates unique constraint "oauth_tokens_provider_external_user_id_key" (23505)'
    )
    _override(athlete_id="ath-1", admin_db=admin_db)
    try:
        with patch.object(
            whoop_service, "exchange_oauth_code", AsyncMock(return_value={"access_token": "tok"})
        ), patch.object(whoop_service, "fetch_profile", AsyncMock(return_value={"user_id": "wu-1"})):
            res = client.get("/v1/sync/oauth/whoop/callback", params={"code": "abc", "state": sign_state("ath-1", "whoop")})
            done = client.post("/v1/sync/oauth/whoop/complete", json={"result": _result_code(res)})
        assert done.status_code == 409
    finally:
        _teardown()


def test_pending_link_tokens_are_encrypted_at_rest(monkeypatch):
    from cryptography.fernet import Fernet
    from app.services import oauth_state, token_crypto

    monkeypatch.setattr(token_crypto.settings, "OAUTH_TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    token_crypto._fernet.cache_clear()
    try:
        code = _run_async(oauth_state.stash_pending_link("ath-1", "whoop", {"access_token": "secret-tok"}))
        _, blob = oauth_state._pending_local[code]
        assert "secret-tok" not in blob
        pending = _run_async(oauth_state.take_pending_link(code, "whoop"))
        assert pending.athlete_id == "ath-1" and pending.data["access_token"] == "secret-tok"
    finally:
        token_crypto._fernet.cache_clear()


def test_pending_link_uses_redis_getdel_when_available(monkeypatch):
    from app.services import oauth_state

    class _Redis:
        def __init__(self):
            self.data = {}

        async def set(self, k, v, ex=None):
            self.data[k] = v

        async def getdel(self, k):
            return self.data.pop(k, None)

    r = _Redis()
    monkeypatch.setattr(oauth_state, "get_redis", lambda: r)
    code = _run_async(oauth_state.stash_pending_link("ath-1", "strava", {"access_token": "t"}))
    assert code not in oauth_state._pending_local and r.data
    assert _run_async(oauth_state.take_pending_link(code, "strava")).athlete_id == "ath-1"
    with pytest.raises(oauth_state.OAuthStateError):
        _run_async(oauth_state.take_pending_link(code, "strava"))


def test_clean_intervals_athlete_id_strips():
    assert sync_router._clean_intervals_athlete_id("  123  ") == "123"


def test_clean_intervals_athlete_id_empty_raises():
    with pytest.raises(Exception):
        sync_router._clean_intervals_athlete_id("   ")


def test_clean_intervals_api_key_strips():
    assert sync_router._clean_intervals_api_key(" key ") == "key"


def test_clean_intervals_api_key_empty_raises():
    with pytest.raises(Exception):
        sync_router._clean_intervals_api_key("")


def test_build_whoop_oauth_authorize_url_contains_state():
    url = sync_router.build_whoop_oauth_authorize_url("ath-1", None)
    state = parse_qs(urlparse(url).query)["state"][0]
    assert verify_state(state, "whoop").athlete_id == "ath-1"
    assert "client_id=" in url


def test_build_strava_oauth_authorize_url_contains_state():
    url = sync_router.build_strava_oauth_authorize_url("ath-1", None)
    state = parse_qs(urlparse(url).query)["state"][0]
    assert verify_state(state, "strava").athlete_id == "ath-1"
    assert "approval_prompt=force" in url
    assert "strava.com/oauth/authorize" in url


def test_oauth_connected_success_response_whoop():
    resp = sync_router._oauth_connected_success_response("astrapheai://x", "whoop")
    assert resp.status_code == 200
    assert b"WHOOP approved" in resp.body


def test_oauth_connected_success_response_strava():
    resp = sync_router._oauth_connected_success_response("astrapheai://x", "strava")
    assert b"Strava approved" in resp.body


def test_oauth_connected_success_response_unknown_provider_defaults_to_whoop():
    resp = sync_router._oauth_connected_success_response("astrapheai://x", "polar")
    assert b"WHOOP approved" in resp.body


def test_oauth_connected_success_response_garmin_theme():
    resp = sync_router._oauth_connected_success_response("astrapheai://x", "garmin")
    assert b"Garmin approved" in resp.body


def test_webhook_int_none():
    assert sync_router._webhook_int(None) is None


def test_webhook_int_bool_rejected():
    assert sync_router._webhook_int(True) is None


def test_webhook_int_valid():
    assert sync_router._webhook_int("42") == 42


def test_webhook_int_invalid():
    assert sync_router._webhook_int("abc") is None


def test_map_garmin_sport_known():
    assert sync_router.map_garmin_sport("RUNNING") == "run"
    assert sync_router.map_garmin_sport("YOGA") == "mobility"


def test_map_garmin_sport_unknown():
    assert sync_router.map_garmin_sport("SOMETHING_ELSE") == "other"


def test_map_whoop_sport_string_variants():
    assert sync_router.map_whoop_sport("running") == "run"
    assert sync_router.map_whoop_sport("weight lifting") == "strength"
    assert sync_router.map_whoop_sport("cycling") == "bike"
    assert sync_router.map_whoop_sport("swim") == "swim"
    assert sync_router.map_whoop_sport("row") == "row"
    assert sync_router.map_whoop_sport("yoga") == "mobility"


def test_map_whoop_sport_numeric_string_falls_through_to_id_mapping():
    assert sync_router.map_whoop_sport("1") == "run"
    assert sync_router.map_whoop_sport("999") == "other"


def test_map_whoop_sport_unknown_string_is_other():
    assert sync_router.map_whoop_sport("underwater basket weaving") == "other"


def test_map_whoop_sport_int_id_mapping():
    assert sync_router.map_whoop_sport(8) == "bike"
    assert sync_router.map_whoop_sport(66) == "strength"
    assert sync_router.map_whoop_sport(70) == "swim"
    assert sync_router.map_whoop_sport(44) == "mobility"
    assert sync_router.map_whoop_sport(12345) == "other"


def test_map_whoop_sport_other_type_is_other():
    assert sync_router.map_whoop_sport(None) == "other"
    assert sync_router.map_whoop_sport(3.5) == "other"


def test_get_athlete_by_garmin_id_none_input():
    assert sync_router.get_athlete_by_garmin_id(MagicMock(), None) is None


def test_get_athlete_by_garmin_id_found():
    db = MagicMock()
    db.table.return_value.select.return_value.eq.return_value.eq.return_value.execute.return_value = SimpleNamespace(
        data=[{"athlete_id": "ath-1"}]
    )
    assert sync_router.get_athlete_by_garmin_id(db, "g1") == "ath-1"


def test_get_athlete_by_garmin_id_not_found():
    db = MagicMock()
    db.table.return_value.select.return_value.eq.return_value.eq.return_value.execute.return_value = SimpleNamespace(
        data=[]
    )
    assert sync_router.get_athlete_by_garmin_id(db, "g1") is None


# ---------------------------------------------------------------------------
# _lookup_strava_owner_token
# ---------------------------------------------------------------------------


def test_lookup_strava_owner_token_success_first_try():
    db = MagicMock()
    db.table.return_value.select.return_value.eq.return_value.eq.return_value.maybe_single.return_value.execute.return_value = SimpleNamespace(
        data={"athlete_id": "ath-1"}
    )
    result = _run_async(sync_router._lookup_strava_owner_token(db, 999))
    assert result.data == {"athlete_id": "ath-1"}


def test_lookup_strava_owner_token_retries_once_then_succeeds():
    query = MagicMock()
    query.execute.side_effect = [RuntimeError("transient"), SimpleNamespace(data={"athlete_id": "ath-1"})]
    db = MagicMock()
    db.table.return_value.select.return_value.eq.return_value.eq.return_value.maybe_single.return_value = query

    with patch.object(sync_router.asyncio, "sleep", AsyncMock()):
        result = _run_async(sync_router._lookup_strava_owner_token(db, 999))
    assert result.data == {"athlete_id": "ath-1"}


def test_lookup_strava_owner_token_raises_after_two_failures():
    query = MagicMock()
    query.execute.side_effect = RuntimeError("permanent")
    db = MagicMock()
    db.table.return_value.select.return_value.eq.return_value.eq.return_value.maybe_single.return_value = query

    with patch.object(sync_router.asyncio, "sleep", AsyncMock()):
        with pytest.raises(RuntimeError, match="permanent"):
            _run_async(sync_router._lookup_strava_owner_token(db, 999))


# ---------------------------------------------------------------------------
# GET /v1/sync/strava/webhook (verify)
# ---------------------------------------------------------------------------


def test_strava_webhook_verify_success():
    with patch.object(sync_router.settings, "STRAVA_WEBHOOK_VERIFY_TOKEN", "secret-token"):
        res = client.get(
            "/v1/sync/strava/webhook",
            params={"hub.mode": "subscribe", "hub.verify_token": "secret-token", "hub.challenge": "abc123"},
        )
    assert res.status_code == 200
    assert res.json() == {"hub.challenge": "abc123"}


def test_strava_webhook_verify_wrong_token_403():
    with patch.object(sync_router.settings, "STRAVA_WEBHOOK_VERIFY_TOKEN", "secret-token"):
        res = client.get(
            "/v1/sync/strava/webhook",
            params={"hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "abc123"},
        )
    assert res.status_code == 403


# ---------------------------------------------------------------------------
# POST /v1/sync/strava/webhook
# ---------------------------------------------------------------------------


def test_strava_webhook_invalid_json_returns_200():
    res = client.post("/v1/sync/strava/webhook", content=b"not json", headers={"content-type": "application/json"})
    assert res.status_code == 200


def test_strava_webhook_missing_owner_id_returns_200():
    res = client.post("/v1/sync/strava/webhook", json={"subscription_id": 4242, "aspect_type": "create", "object_type": "activity"})
    assert res.status_code == 200


def test_strava_webhook_lookup_failure_returns_500():
    admin_db = MagicMock()
    admin_db.table.return_value.select.return_value.eq.return_value.eq.return_value.maybe_single.return_value.execute.side_effect = RuntimeError(
        "db down"
    )
    app.dependency_overrides[get_admin_db] = lambda: admin_db
    try:
        with patch.object(sync_router.asyncio, "sleep", AsyncMock()):
            res = client.post(
                "/v1/sync/strava/webhook",
                json={"subscription_id": 4242, "aspect_type": "create", "object_type": "activity", "object_id": 1, "owner_id": 999},
            )
        assert res.status_code == 500
    finally:
        _teardown()


def test_strava_webhook_unknown_owner_returns_200():
    admin_db = MagicMock()
    admin_db.table.return_value.select.return_value.eq.return_value.eq.return_value.maybe_single.return_value.execute.return_value = SimpleNamespace(
        data=None
    )
    app.dependency_overrides[get_admin_db] = lambda: admin_db
    try:
        res = client.post(
            "/v1/sync/strava/webhook",
            json={"subscription_id": 4242, "aspect_type": "create", "object_type": "activity", "object_id": 1, "owner_id": 999},
        )
        assert res.status_code == 200
    finally:
        _teardown()


def test_strava_webhook_create_schedules_ingest():
    admin_db = MagicMock()
    admin_db.table.return_value.select.return_value.eq.return_value.eq.return_value.maybe_single.return_value.execute.return_value = SimpleNamespace(
        data={"athlete_id": "ath-1"}
    )
    app.dependency_overrides[get_admin_db] = lambda: admin_db
    try:
        with patch.object(strava_service, "ingest_strava_activity", AsyncMock()):
            res = client.post(
                "/v1/sync/strava/webhook",
                json={"subscription_id": 4242, "aspect_type": "create", "object_type": "activity", "object_id": 111, "owner_id": 999},
            )
        assert res.status_code == 200
    finally:
        _teardown()


def test_strava_webhook_delete_purges_the_activity():
    admin_db = MagicMock()
    admin_db.table.return_value.select.return_value.eq.return_value.eq.return_value.maybe_single.return_value.execute.return_value = SimpleNamespace(
        data={"athlete_id": "ath-1"}
    )
    app.dependency_overrides[get_admin_db] = lambda: admin_db
    from app.services import strava_purge

    try:
        with patch.object(
            strava_purge, "delete_strava_activity", return_value=strava_purge.PurgeReport()
        ) as purge:
            res = client.post(
                "/v1/sync/strava/webhook",
                json={"subscription_id": 4242, "aspect_type": "delete", "object_type": "activity", "object_id": 111, "owner_id": 999},
            )
        assert res.status_code == 200
        # Scoped to the athlete the owner id resolved to (see test_strava_disable_purge.py).
        purge.assert_called_once_with(admin_db, "ath-1", 111)
    finally:
        _teardown()


# ---------------------------------------------------------------------------
# GET /v1/sync/status
# ---------------------------------------------------------------------------


def _status_admin_db(rows):
    admin_db = MagicMock()
    q = admin_db.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value
    q.execute.return_value = SimpleNamespace(data=rows)
    return admin_db


def _garmin_user_db():
    user_db = MagicMock()
    user_db.table.return_value.select.return_value.eq.return_value.execute.return_value = SimpleNamespace(
        data=[{"provider": "garmin"}]
    )
    return user_db


def test_sync_status_garmin_official_reports_last_push(monkeypatch):
    monkeypatch.setattr(sync_router.settings, "GARMIN_CREDENTIAL_LOGIN_ENABLED", False)
    admin_db = _status_admin_db(
        [{"provider": "garmin", "auth_method": "oauth2", "last_push_at": "2027-01-01T10:00:00+00:00", "last_synced_on": None}]
    )
    _override(athlete_id="ath-1", user_db=_garmin_user_db(), admin_db=admin_db)
    try:
        garmin = client.get("/v1/sync/status").json()["integrations"]["garmin"]
    finally:
        _teardown()
    assert garmin == {
        "connected": True,
        "needs_reconnect": False,
        "auth_method": "oauth2",
        "last_sync": "2027-01-01T10:00:00+00:00",
    }
    # Scoped to the caller and to non-secret columns only.
    cols = admin_db.table.return_value.select.call_args.args[0]
    assert "token" not in cols and "auth_method" in cols and "last_push_at" in cols
    assert admin_db.table.return_value.select.return_value.eq.call_args.args == ("athlete_id", "ath-1")


@pytest.mark.parametrize("enabled,needs", [(False, True), (True, False)])
def test_sync_status_garmin_credential_needs_reconnect_when_login_off(monkeypatch, enabled, needs):
    monkeypatch.setattr(sync_router.settings, "GARMIN_CREDENTIAL_LOGIN_ENABLED", enabled)
    admin_db = _status_admin_db(
        [{"provider": "garmin", "auth_method": "credential", "last_push_at": None, "last_synced_on": "2026-12-30"}]
    )
    _override(user_db=_garmin_user_db(), admin_db=admin_db)
    try:
        garmin = client.get("/v1/sync/status").json()["integrations"]["garmin"]
    finally:
        _teardown()
    assert garmin["needs_reconnect"] is needs
    assert garmin["auth_method"] == "credential" and garmin["last_sync"] == "2026-12-30"


def test_sync_status_garmin_null_auth_method_is_credential(monkeypatch):
    monkeypatch.setattr(sync_router.settings, "GARMIN_CREDENTIAL_LOGIN_ENABLED", False)
    admin_db = _status_admin_db([{"provider": "garmin", "auth_method": None, "last_synced_on": None}])
    _override(user_db=_garmin_user_db(), admin_db=admin_db)
    try:
        garmin = client.get("/v1/sync/status").json()["integrations"]["garmin"]
    finally:
        _teardown()
    assert garmin["auth_method"] == "credential" and garmin["needs_reconnect"] is True


def test_sync_status_garmin_details_failure_keeps_status_working():
    admin_db = MagicMock()
    admin_db.table.side_effect = RuntimeError("column last_push_at does not exist")
    _override(user_db=_garmin_user_db(), admin_db=admin_db)
    try:
        res = client.get("/v1/sync/status")
    finally:
        _teardown()
    assert res.status_code == 200
    assert res.json()["integrations"]["garmin"] == {
        "connected": True, "needs_reconnect": False, "auth_method": None, "last_sync": None,
    }


def test_sync_status_garmin_not_connected_skips_admin_query():
    admin_db = MagicMock()
    user_db = MagicMock()
    user_db.table.return_value.select.return_value.eq.return_value.execute.return_value = SimpleNamespace(data=[])
    _override(user_db=user_db, admin_db=admin_db)
    try:
        garmin = client.get("/v1/sync/status").json()["integrations"]["garmin"]
    finally:
        _teardown()
    assert garmin == {"connected": False, "needs_reconnect": False, "auth_method": None, "last_sync": None}
    admin_db.table.assert_not_called()


def test_get_sync_status_reports_connected_providers():
    user_db = MagicMock()
    user_db.table.return_value.select.return_value.eq.return_value.execute.return_value = SimpleNamespace(
        data=[{"provider": "strava"}, {"provider": "whoop"}]
    )
    _override(user_db=user_db)
    try:
        res = client.get("/v1/sync/status")
        assert res.status_code == 200
        integrations = res.json()["integrations"]
        assert integrations["strava"]["connected"] is True
        assert integrations["whoop"]["connected"] is True
        assert integrations["garmin"]["connected"] is False
        assert integrations["healthkit"]["connected"] is False
    finally:
        _teardown()


# ---------------------------------------------------------------------------
# DELETE /v1/sync/{provider}
# ---------------------------------------------------------------------------


def test_unlink_integration_blank_provider_404():
    # Not a known provider: 404 from the provider check, before auth.
    _override(admin_db=MagicMock())
    try:
        res = client.delete("/v1/sync/%20")
        assert res.status_code == 404
    finally:
        _teardown()


def test_unlink_integration_success_fully_removed():
    user_db = MagicMock()
    user_db.table.return_value.delete.return_value.eq.return_value.eq.return_value.execute.return_value = SimpleNamespace(
        data=None
    )
    user_db.table.return_value.select.return_value.eq.return_value.eq.return_value.execute.return_value = SimpleNamespace(
        data=[]
    )
    _override(admin_db=user_db)
    try:
        res = client.delete("/v1/sync/strava")
        assert res.status_code == 200
        body = res.json()
        assert body["connected"] is False
        assert "unlinked successfully" in body["message"]
        # scoped to the caller's athlete even though it runs with the service role
        user_db.table.return_value.delete.return_value.eq.assert_called_with("athlete_id", "athlete-1")
    finally:
        _teardown()


def test_unlink_integration_still_connected_after_delete():
    user_db = MagicMock()
    user_db.table.return_value.delete.return_value.eq.return_value.eq.return_value.execute.return_value = SimpleNamespace(
        data=None
    )
    user_db.table.return_value.select.return_value.eq.return_value.eq.return_value.execute.return_value = SimpleNamespace(
        data=[{"id": "tok-1"}]
    )
    _override(admin_db=user_db)
    try:
        res = client.delete("/v1/sync/strava")
        assert res.status_code == 200
        body = res.json()
        assert body["connected"] is True
        assert "unlink requested" in body["message"]
    finally:
        _teardown()


# ---------------------------------------------------------------------------
# POST /v1/sync/refresh-strain
# ---------------------------------------------------------------------------


def test_refresh_strain_scores_now():
    admin_db = MagicMock()
    _override(admin_db=admin_db)
    try:
        with patch.object(
            sync_router, "refresh_all_daily_strain_sync", return_value={"updated": 3}
        ), patch.object(sync_router, "invalidate_context_cache") as mock_invalidate:
            res = client.post("/v1/sync/refresh-strain")
        assert res.status_code == 200
        body = res.json()
        assert body["status"] == "success"
        assert body["updated"] == 3
        mock_invalidate.assert_called_once_with("athlete-1")
    finally:
        _teardown()


# ---------------------------------------------------------------------------
# POST /v1/sync/reprocess-metrics
# ---------------------------------------------------------------------------


def _gotrue_admin(is_admin: bool):
    """GoTrue's answer for the fresh admin check (require_fresh_admin)."""
    return patch(
        "app.dependencies._auth_get_user",
        AsyncMock(return_value=SimpleNamespace(user=SimpleNamespace(id="u-1", app_metadata={"is_admin": is_admin}))),
    )


_BEARER = {"Authorization": "Bearer test-token"}


def test_reprocess_metrics_now_default_is_strain_refresh():
    admin_db = MagicMock()
    _override(admin_db=admin_db, user_db=MagicMock())
    try:
        with patch.object(
            sync_router, "refresh_all_daily_strain_sync", return_value={"updated": 1}
        ), patch.object(sync_router, "invalidate_context_cache"), patch(
            "app.dependencies._auth_get_user", AsyncMock()
        ) as gotrue:
            res = client.post("/v1/sync/reprocess-metrics", headers=_BEARER)
        # The fast path needs no admin check.
        gotrue.assert_not_awaited()
        assert res.status_code == 200
        assert res.json()["mode"] == "strain_refresh"
    finally:
        _teardown()


def test_reprocess_metrics_now_full_success():
    admin_db = MagicMock()
    _override(admin_db=admin_db, user_db=MagicMock())
    try:
        with patch.object(
            sync_router, "reprocess_athlete_metrics", AsyncMock(return_value={"workouts": 5})
        ), patch.object(sync_router, "invalidate_context_cache"), _gotrue_admin(True):
            res = client.post("/v1/sync/reprocess-metrics", params={"full": "true"}, headers=_BEARER)
        assert res.status_code == 200
        body = res.json()
        assert body["mode"] == "full"
        assert body["workouts"] == 5
    finally:
        _teardown()


def test_reprocess_metrics_full_is_admin_only():
    admin_db = MagicMock()
    _override(admin_db=admin_db, user_db=MagicMock())
    try:
        with patch.object(sync_router, "reprocess_athlete_metrics", AsyncMock()) as full, _gotrue_admin(False):
            res = client.post("/v1/sync/reprocess-metrics", params={"full": "true"}, headers=_BEARER)
        assert res.status_code == 403
        assert res.json()["detail"] == "Full reprocess is admin-only"
        full.assert_not_awaited()
    finally:
        _teardown()


def test_reprocess_metrics_full_ignores_a_stale_cached_admin_flag():
    # The user-config cache said admin, but GoTrue (asked fresh) says the grant was revoked.
    admin_db = MagicMock()
    _override(admin_db=admin_db, user_db=MagicMock(), is_admin=True)
    try:
        with patch.object(sync_router, "reprocess_athlete_metrics", AsyncMock()) as full, _gotrue_admin(False) as gotrue:
            res = client.post("/v1/sync/reprocess-metrics", params={"full": "true"}, headers=_BEARER)
        assert res.status_code == 403
        gotrue.assert_awaited_once()
        full.assert_not_awaited()
    finally:
        _teardown()


def test_reprocess_metrics_now_full_failure_returns_500():
    admin_db = MagicMock()
    _override(admin_db=admin_db, user_db=MagicMock())
    try:
        with patch.object(
            sync_router, "reprocess_athlete_metrics", AsyncMock(side_effect=RuntimeError("boom"))
        ), _gotrue_admin(True):
            res = client.post("/v1/sync/reprocess-metrics", params={"full": "true"}, headers=_BEARER)
        assert res.status_code == 500
    finally:
        _teardown()


# ---------------------------------------------------------------------------
# POST /v1/sync/whoop/backfill-biometrics
# ---------------------------------------------------------------------------


def test_whoop_backfill_biometrics_now_not_connected():
    admin_db = MagicMock()
    admin_db.table.return_value.select.return_value.eq.return_value.eq.return_value.maybe_single.return_value.execute.return_value = SimpleNamespace(
        data=None
    )
    _override(admin_db=admin_db)
    try:
        res = client.post("/v1/sync/whoop/backfill-biometrics")
        assert res.status_code == 400
    finally:
        _teardown()


def test_whoop_backfill_biometrics_now_success():
    admin_db = MagicMock()
    admin_db.table.return_value.select.return_value.eq.return_value.eq.return_value.maybe_single.return_value.execute.return_value = SimpleNamespace(
        data={"access_token": "tok"}
    )
    _override(admin_db=admin_db)
    try:
        with patch.object(sync_router, "backfill_biometrics_only", AsyncMock()):
            res = client.post("/v1/sync/whoop/backfill-biometrics", params={"days": 999})
        assert res.status_code == 200
        body = res.json()
        assert body["scheduled"] is True
        assert body["days"] == 365  # clamped
    finally:
        _teardown()


# ---------------------------------------------------------------------------
# POST /v1/sync/whoop/backfill
# ---------------------------------------------------------------------------


def test_whoop_backfill_now_not_connected():
    admin_db = MagicMock()
    admin_db.table.return_value.select.return_value.eq.return_value.eq.return_value.maybe_single.return_value.execute.return_value = SimpleNamespace(
        data=None
    )
    _override(user_db=MagicMock(), admin_db=admin_db)
    try:
        res = client.post("/v1/sync/whoop/backfill")
        assert res.status_code == 400
    finally:
        _teardown()


def test_whoop_backfill_now_success():
    admin_db = MagicMock()
    admin_db.table.return_value.select.return_value.eq.return_value.eq.return_value.maybe_single.return_value.execute.return_value = SimpleNamespace(
        data={"access_token": "tok"}
    )
    _override(user_db=MagicMock(), admin_db=admin_db)
    try:
        with patch.object(sync_router, "backfill_historical_data", AsyncMock()):
            res = client.post("/v1/sync/whoop/backfill", params={"days": 0})
        assert res.status_code == 200
        assert res.json()["days"] == 1  # clamped up
    finally:
        _teardown()


# ---------------------------------------------------------------------------
# POST /v1/sync/strava/backfill
# ---------------------------------------------------------------------------


def test_strava_backfill_now_not_connected():
    admin_db = MagicMock()
    _override(admin_db=admin_db)
    try:
        with patch.object(strava_service, "get_valid_token", AsyncMock(return_value=None)):
            res = client.post("/v1/sync/strava/backfill")
        assert res.status_code == 400
    finally:
        _teardown()


def test_strava_backfill_now_missing_strava_athlete_id():
    admin_db = MagicMock()
    admin_db.table.return_value.select.return_value.eq.return_value.eq.return_value.maybe_single.return_value.execute.return_value = SimpleNamespace(
        data=None
    )
    _override(admin_db=admin_db)
    try:
        with patch.object(strava_service, "get_valid_token", AsyncMock(return_value="tok")):
            res = client.post("/v1/sync/strava/backfill")
        assert res.status_code == 400
        assert "not found" in res.json()["detail"]
    finally:
        _teardown()


def test_strava_backfill_now_invalid_strava_athlete_id():
    admin_db = MagicMock()
    admin_db.table.return_value.select.return_value.eq.return_value.eq.return_value.maybe_single.return_value.execute.return_value = SimpleNamespace(
        data={"external_user_id": "not-a-number"}
    )
    _override(admin_db=admin_db)
    try:
        with patch.object(strava_service, "get_valid_token", AsyncMock(return_value="tok")):
            res = client.post("/v1/sync/strava/backfill")
        assert res.status_code == 400
        assert "Invalid Strava athlete ID" in res.json()["detail"]
    finally:
        _teardown()


def test_strava_backfill_now_success():
    admin_db = MagicMock()
    admin_db.table.return_value.select.return_value.eq.return_value.eq.return_value.maybe_single.return_value.execute.return_value = SimpleNamespace(
        data={"external_user_id": "999"}
    )
    _override(admin_db=admin_db)
    try:
        with patch.object(strava_service, "get_valid_token", AsyncMock(return_value="tok")), patch.object(
            sync_router, "strava_backfill", AsyncMock()
        ):
            res = client.post("/v1/sync/strava/backfill", params={"days": 30})
        assert res.status_code == 200
        assert res.json()["scheduled"] is True
    finally:
        _teardown()


# ---------------------------------------------------------------------------
# POST /v1/sync/intervals-icu/backfill
# ---------------------------------------------------------------------------


def test_intervals_icu_backfill_now_not_connected():
    admin_db = MagicMock()
    admin_db.table.return_value.select.return_value.eq.return_value.eq.return_value.maybe_single.return_value.execute.return_value = SimpleNamespace(
        data=None
    )
    _override(admin_db=admin_db)
    try:
        res = client.post("/v1/sync/intervals-icu/backfill")
        assert res.status_code == 400
    finally:
        _teardown()


def test_intervals_icu_backfill_now_success():
    admin_db = MagicMock()
    admin_db.table.return_value.select.return_value.eq.return_value.eq.return_value.maybe_single.return_value.execute.return_value = SimpleNamespace(
        data={"access_token": "key", "external_user_id": "123"}
    )
    _override(admin_db=admin_db)
    try:
        with patch.object(intervals_icu_service, "backfill_historical_data", AsyncMock()):
            res = client.post("/v1/sync/intervals-icu/backfill")
        assert res.status_code == 200
        assert res.json()["scheduled"] is True
    finally:
        _teardown()


# ---------------------------------------------------------------------------
# POST /v1/sync/intervals-icu/connect
# ---------------------------------------------------------------------------


def test_intervals_icu_connect_success():
    admin_db = MagicMock()
    _override(admin_db=admin_db)
    try:
        with patch.object(intervals_icu_service, "verify_credentials", AsyncMock()), patch.object(
            sync_router, "_schedule_intervals_backfill"
        ) as mock_schedule:
            res = client.post(
                "/v1/sync/intervals-icu/connect",
                json={"intervals_athlete_id": "123", "api_key": "key", "days": 45},
            )
        assert res.status_code == 200
        body = res.json()
        assert body["status"] == "success"
        assert body["days"] == 45
        mock_schedule.assert_called_once()
    finally:
        _teardown()


def test_schedule_intervals_backfill_uses_background_tasks_when_present():
    bg = MagicMock()
    sync_router._schedule_intervals_backfill(bg, "ath-1", "123", "key", MagicMock(), 30)
    bg.add_task.assert_called_once()


def test_schedule_intervals_backfill_falls_back_to_create_task():
    async def _runner():
        with patch.object(sync_router.asyncio, "create_task") as mock_create_task:
            sync_router._schedule_intervals_backfill(None, "ath-1", "123", "key", MagicMock(), 30)
            mock_create_task.assert_called_once()

    _run_async(_runner())


# ---------------------------------------------------------------------------
# GET /v1/sync/oauth/whoop/authorize
# ---------------------------------------------------------------------------


def test_whoop_oauth_authorize_json_url():
    _override()
    try:
        res = client.get("/v1/sync/oauth/whoop/authorize", params={"json_url": "true"})
        assert res.status_code == 200
        assert "url" in res.json()
    finally:
        _teardown()


def test_whoop_oauth_authorize_redirect():
    _override()
    try:
        res = client.get("/v1/sync/oauth/whoop/authorize", follow_redirects=False)
        assert res.status_code in (302, 307)
    finally:
        _teardown()


# ---------------------------------------------------------------------------
# GET /v1/sync/oauth/strava/authorize
# ---------------------------------------------------------------------------


def test_strava_oauth_authorize_not_configured_503():
    _override()
    try:
        with patch.object(sync_router.settings, "STRAVA_CLIENT_ID", ""):
            res = client.get("/v1/sync/oauth/strava/authorize")
        assert res.status_code == 503
    finally:
        _teardown()


def test_strava_oauth_authorize_json_url():
    _override()
    try:
        with patch.object(sync_router.settings, "STRAVA_CLIENT_ID", "id"), patch.object(
            sync_router.settings, "STRAVA_CLIENT_SECRET", "secret"
        ):
            res = client.get("/v1/sync/oauth/strava/authorize", params={"json_url": "true"})
        assert res.status_code == 200
        assert "url" in res.json()
    finally:
        _teardown()


# ---------------------------------------------------------------------------
# GET /v1/sync/oauth/whoop/callback
# ---------------------------------------------------------------------------


def test_whoop_oauth_callback_missing_athlete_id_returns_error_dict():
    admin_db = MagicMock()
    app.dependency_overrides[get_admin_db] = lambda: admin_db
    try:
        with patch.object(
            whoop_service, "exchange_oauth_code", AsyncMock(return_value={"access_token": "tok"})
        ):
            res = client.get(
                "/v1/sync/oauth/whoop/callback", params={"code": "abc", "state": "undefined"}
            )
        assert res.status_code == 400
    finally:
        _teardown()


def test_whoop_oauth_callback_success_html_response():
    admin_db = MagicMock()
    app.dependency_overrides[get_admin_db] = lambda: admin_db
    try:
        with patch.object(
            whoop_service, "exchange_oauth_code", AsyncMock(return_value={"access_token": "tok", "refresh_token": "r"})
        ), patch.object(
            whoop_service, "fetch_profile", AsyncMock(return_value={"user_id": "wu-1"})
        ), patch.object(sync_router, "backfill_historical_data", AsyncMock()):
            res = client.get(
                "/v1/sync/oauth/whoop/callback", params={"code": "abc", "state": sign_state("ath-1", "whoop")}
            )
        assert res.status_code == 200
        assert b"WHOOP approved" in res.content
        assert b"://connected?provider=whoop&amp;result=" in res.content
        admin_db.table.assert_not_called()  # nothing linked until /complete
    finally:
        _teardown()


def test_whoop_oauth_callback_success_with_web_return_redirects():
    admin_db = MagicMock()
    app.dependency_overrides[get_admin_db] = lambda: admin_db
    try:
        with patch.object(
            whoop_service, "exchange_oauth_code", AsyncMock(return_value={"access_token": "tok"})
        ), patch.object(
            whoop_service, "fetch_profile", AsyncMock(side_effect=RuntimeError("profile fetch failed"))
        ), patch.object(sync_router, "backfill_historical_data", AsyncMock()):
            res = client.get(
                "/v1/sync/oauth/whoop/callback",
                params={"code": "abc", "state": sign_state("ath-1", "whoop", "https://app.astrapheai.com/done")},
                follow_redirects=False,
            )
        assert res.status_code in (302, 307)
        assert "app.astrapheai.com" in res.headers["location"]
    finally:
        _teardown()


def test_whoop_oauth_callback_exchange_failure_deep_links_error():
    admin_db = MagicMock()
    app.dependency_overrides[get_admin_db] = lambda: admin_db
    try:
        with patch.object(
            whoop_service, "exchange_oauth_code", AsyncMock(side_effect=RuntimeError("exchange failed"))
        ):
            res = client.get(
                "/v1/sync/oauth/whoop/callback", params={"code": "abc", "state": sign_state("ath-1", "whoop")}
            )
        assert res.status_code == 200
        assert res.headers["content-type"].startswith("text/html")
        assert b"://connected?provider=whoop&amp;error=failed" in res.content
        assert b"WHOOP connection failed" in res.content
        assert b"result=" not in res.content
    finally:
        _teardown()


def test_whoop_oauth_callback_exchange_failure_with_web_return_redirects_with_error():
    with patch.object(whoop_service, "exchange_oauth_code", AsyncMock(side_effect=RuntimeError("boom"))):
        res = client.get(
            "/v1/sync/oauth/whoop/callback",
            params={"code": "abc", "state": sign_state("ath-1", "whoop", "https://app.astrapheai.com/done")},
            follow_redirects=False,
        )
    assert res.status_code in (302, 307)
    loc = urlparse(res.headers["location"])
    assert loc.netloc == "app.astrapheai.com" and loc.path == "/done"
    assert parse_qs(loc.query) == {"provider": ["whoop"], "error": ["failed"]}


def test_whoop_oauth_callback_cancel_without_code_is_not_422():
    """WHOOP sends error=access_denied and no code when the user declines."""
    with patch.object(whoop_service, "exchange_oauth_code", AsyncMock()) as exch:
        res = client.get(
            "/v1/sync/oauth/whoop/callback",
            params={"error": "access_denied", "state": sign_state("ath-1", "whoop")},
        )
    assert res.status_code == 200
    assert b"://connected?provider=whoop&amp;error=cancelled" in res.content
    assert b"WHOOP connection cancelled" in res.content
    exch.assert_not_awaited()


def test_whoop_oauth_callback_cancel_with_web_return_redirects():
    res = client.get(
        "/v1/sync/oauth/whoop/callback",
        params={"error": "access_denied", "state": sign_state("ath-1", "whoop", "https://app.astrapheai.com/x?y=1")},
        follow_redirects=False,
    )
    assert res.status_code in (302, 307)
    assert parse_qs(urlparse(res.headers["location"]).query) == {"y": ["1"], "provider": ["whoop"], "error": ["cancelled"]}


def test_whoop_oauth_callback_other_provider_error_is_failed():
    res = client.get(
        "/v1/sync/oauth/whoop/callback",
        params={"error": "server_error", "state": sign_state("ath-1", "whoop")},
    )
    assert b"error=failed" in res.content


def test_whoop_oauth_callback_unverifiable_state_shows_page_with_links(monkeypatch):
    monkeypatch.setattr(sync_router.settings, "WEB_APP_URL", "https://app.example.test")
    with patch.object(whoop_service, "exchange_oauth_code", AsyncMock()) as exch:
        res = client.get("/v1/sync/oauth/whoop/callback", params={"code": "abc", "state": "forged"})
    assert res.status_code == 400
    assert res.headers["content-type"].startswith("text/html")
    assert b"This connect link has expired" in res.content
    assert b"://connected?provider=whoop&amp;error=expired" in res.content
    assert b'href="https://app.example.test"' in res.content
    assert b"window.location.href" not in res.content  # no auto-redirect for an unknown caller
    exch.assert_not_awaited()


def test_whoop_oauth_callback_cancel_without_state_says_cancelled():
    res = client.get("/v1/sync/oauth/whoop/callback", params={"error": "access_denied"})
    assert res.status_code == 400
    assert b"WHOOP connection cancelled" in res.content
    assert b"error=cancelled" in res.content


def test_oauth_callback_state_check_unavailable_is_503_page():
    with patch.object(sync_router, "consume_nonce", AsyncMock(side_effect=sync_router.OAuthStateUnavailable("down"))):
        res = client.get(
            "/v1/sync/oauth/whoop/callback", params={"code": "abc", "state": sign_state("ath-1", "whoop")}
        )
    assert res.status_code == 503
    assert b"error=failed" in res.content


def test_oauth_error_page_escapes_and_never_reflects_provider_error():
    res = client.get(
        "/v1/sync/oauth/whoop/callback",
        params={"error": "<script>alert(1)</script>", "state": sign_state("ath-1", "whoop")},
    )
    assert b"<script>alert" not in res.content


# ---------------------------------------------------------------------------
# GET /v1/sync/oauth/strava/callback
# ---------------------------------------------------------------------------


def test_strava_oauth_callback_missing_athlete_id_raises_400():
    admin_db = MagicMock()
    app.dependency_overrides[get_admin_db] = lambda: admin_db
    try:
        res = client.get(
            "/v1/sync/oauth/strava/callback", params={"code": "abc", "state": "undefined"}
        )
        assert res.status_code == 400
    finally:
        _teardown()


def test_strava_oauth_callback_success():
    admin_db = MagicMock()
    app.dependency_overrides[get_admin_db] = lambda: admin_db
    try:
        with patch.object(
            strava_service,
            "exchange_oauth_code",
            AsyncMock(return_value={"access_token": "tok", "refresh_token": "r", "athlete": {"id": 999}}),
        ), patch.object(
            strava_service, "strava_oauth_expires_at_iso", return_value=None
        ), patch.object(sync_router, "strava_backfill", AsyncMock()):
            res = client.get(
                "/v1/sync/oauth/strava/callback", params={"code": "abc", "state": sign_state("ath-1", "strava")}
            )
        assert res.status_code == 200
        assert b"Strava approved" in res.content
        admin_db.table.assert_not_called()  # nothing linked until /complete
    finally:
        _teardown()


def test_strava_oauth_callback_resolves_athlete_id_when_missing_from_token():
    admin_db = MagicMock()
    _override(athlete_id="ath-1", admin_db=admin_db)
    try:
        with patch.object(
            strava_service,
            "exchange_oauth_code",
            AsyncMock(return_value={"access_token": "tok", "refresh_token": "r"}),
        ), patch.object(
            strava_service, "get_athlete_strava_id", AsyncMock(return_value=999)
        ), patch.object(
            strava_service, "strava_oauth_expires_at_iso", return_value=None
        ), patch.object(sync_router, "strava_backfill", AsyncMock()) as mock_backfill:
            res = client.get(
                "/v1/sync/oauth/strava/callback", params={"code": "abc", "state": sign_state("ath-1", "strava")}
            )
            assert res.status_code == 200
            mock_backfill.assert_not_awaited()  # nothing happens before /complete
            done = client.post("/v1/sync/oauth/strava/complete", json={"result": _result_code(res)})
        assert done.status_code == 200
        mock_backfill.assert_awaited_once()
        assert mock_backfill.call_args.args[:2] == ("ath-1", 999)
        admin_db.table.return_value.update.assert_called_once_with({"strava_athlete_id": 999})
    finally:
        _teardown()


def test_strava_oauth_callback_no_access_token_deep_links_failed():
    admin_db = MagicMock()
    app.dependency_overrides[get_admin_db] = lambda: admin_db
    try:
        with patch.object(
            strava_service, "exchange_oauth_code", AsyncMock(return_value={"access_token": None})
        ):
            res = client.get(
                "/v1/sync/oauth/strava/callback", params={"code": "abc", "state": sign_state("ath-1", "strava")}
            )
        assert res.status_code == 200
        assert b"://connected?provider=strava&amp;error=failed" in res.content
    finally:
        _teardown()


def test_strava_oauth_callback_cancel_deep_links_cancelled():
    res = client.get(
        "/v1/sync/oauth/strava/callback",
        params={"error": "access_denied", "state": sign_state("ath-1", "strava")},
    )
    assert res.status_code == 200
    assert b"://connected?provider=strava&amp;error=cancelled" in res.content


def test_strava_oauth_callback_unresolved_athlete_id_skips_backfill():
    admin_db = MagicMock()
    _override(athlete_id="ath-1", admin_db=admin_db)
    try:
        with patch.object(
            strava_service,
            "exchange_oauth_code",
            AsyncMock(return_value={"access_token": "tok", "refresh_token": "r"}),
        ), patch.object(
            strava_service, "get_athlete_strava_id", AsyncMock(return_value=None)
        ), patch.object(
            strava_service, "strava_oauth_expires_at_iso", return_value=None
        ), patch.object(sync_router, "strava_backfill", AsyncMock()) as mock_backfill:
            res = client.get(
                "/v1/sync/oauth/strava/callback", params={"code": "abc", "state": sign_state("ath-1", "strava")}
            )
            done = client.post("/v1/sync/oauth/strava/complete", json={"result": _result_code(res)})
        assert res.status_code == 200 and done.status_code == 200
        mock_backfill.assert_not_awaited()
    finally:
        _teardown()


def test_strava_oauth_callback_unexpected_error_deep_links_failed():
    admin_db = MagicMock()
    app.dependency_overrides[get_admin_db] = lambda: admin_db
    try:
        with patch.object(
            strava_service, "exchange_oauth_code", AsyncMock(side_effect=RuntimeError("boom"))
        ):
            res = client.get(
                "/v1/sync/oauth/strava/callback", params={"code": "abc", "state": sign_state("ath-1", "strava")}
            )
        assert res.status_code == 200
        assert b"Strava connection failed" in res.content
        assert b"error=failed" in res.content
    finally:
        _teardown()


# ---------------------------------------------------------------------------
# POST /v1/sync/garmin/webhook/{path_token}
# ---------------------------------------------------------------------------

GARMIN_HOOK = "/v1/sync/garmin/webhook/path-tok"


@pytest.fixture
def garmin_token(monkeypatch):
    monkeypatch.setattr(sync_router.settings, "GARMIN_WEBHOOK_PATH_TOKEN", "path-tok")
    monkeypatch.setattr(sync_router.settings, "GARMIN_CONSUMER_KEY", "client-123")
    # The webhook stores each body (garmin_webhook_jobs) before it answers: a stand-in db
    # (tests that need their own override it).
    app.dependency_overrides[get_admin_db] = lambda: MagicMock()
    yield
    _teardown()


def test_garmin_hmac_route_is_gone(garmin_token):
    """Garmin doesn't sign pushes: the old X-Garmin-Signature route no longer exists,
    with or without a signature."""
    admin_db = MagicMock()
    app.dependency_overrides[get_admin_db] = lambda: admin_db
    try:
        with patch.object(sync_router.settings, "GARMIN_WEBHOOK_SECRET", "shh"):
            res = client.post(
                "/v1/sync/garmin/webhook", json={"activities": []}, headers={"X-Garmin-Signature": "x"}
            )
        assert res.status_code in (404, 405)
        admin_db.table.assert_not_called()
    finally:
        _teardown()


def test_garmin_webhook_without_token_setting_is_disabled(monkeypatch):
    monkeypatch.setattr(sync_router.settings, "GARMIN_WEBHOOK_PATH_TOKEN", None)
    with patch.object(sync_router.garmin_official_ingest, "process_notification", AsyncMock()) as ingest:
        res = client.post(GARMIN_HOOK, json={"bodyComps": [{"userId": "x", "weightInGrams": 1}]})
    assert res.status_code == 404
    ingest.assert_not_awaited()


def test_garmin_webhook_client_id_header_must_match(garmin_token):
    with patch.object(sync_router.garmin_official_ingest, "process_notification", AsyncMock()) as ingest:
        bad = client.post(GARMIN_HOOK, json={"activities": [{"userId": "g"}]}, headers={"garmin-client-id": "other"})
        assert bad.status_code == 401
        ingest.assert_not_awaited()
        good = client.post(
            GARMIN_HOOK, json={"activities": [{"userId": "g"}]}, headers={"garmin-client-id": "client-123"}
        )
        assert good.status_code == 200
        # Absent header: the path token alone decides.
        absent = client.post(GARMIN_HOOK, json={"activities": [{"userId": "g2"}]})
        assert absent.status_code == 200


def test_garmin_webhook_client_id_ignored_without_consumer_key(garmin_token, monkeypatch):
    monkeypatch.setattr(sync_router.settings, "GARMIN_CONSUMER_KEY", None)
    with patch.object(sync_router.garmin_official_ingest, "process_notification", AsyncMock()):
        res = client.post(GARMIN_HOOK, json={"activities": [{"userId": "g3"}]}, headers={"garmin-client-id": "x"})
    assert res.status_code == 200


def test_garmin_webhook_client_id_compared_in_constant_time(garmin_token):
    calls = []
    real = sync_router.hmac.compare_digest

    def spy(a, b):
        calls.append((a, b))
        return real(a, b)

    with patch.object(sync_router.hmac, "compare_digest", side_effect=spy):
        client.post(GARMIN_HOOK, json={}, headers={"garmin-client-id": "nope"})
    assert (b"nope", b"client-123") in calls


def test_garmin_webhook_invalid_json_400(garmin_token):
    res = client.post(GARMIN_HOOK, content=b"not json", headers={"content-type": "application/json"})
    assert res.status_code == 400


def test_garmin_webhook_activity_is_queued_for_ingest(garmin_token):
    admin_db = MagicMock()
    app.dependency_overrides[get_admin_db] = lambda: admin_db
    body = {"activities": [{"userId": "g1", "activityId": 555, "startTimeInSeconds": 1_700_000_000}]}
    try:
        with patch.object(sync_router.garmin_official_ingest, "process_notification", AsyncMock()) as ingest:
            res = client.post(GARMIN_HOOK, json=body)
        assert res.status_code == 200
        ingest.assert_awaited_once()
        assert ingest.await_args.args[0] == body
        assert ingest.await_args.args[1] is admin_db
    finally:
        _teardown()


def test_garmin_webhook_account_event_goes_to_lifecycle_safety_net(garmin_token):
    from app.services import garmin_official_jobs

    admin_db = MagicMock()
    app.dependency_overrides[get_admin_db] = lambda: admin_db
    body = {"deregistrations": [{"userId": "g1"}]}
    try:
        with patch.object(sync_router.garmin_official_ingest, "process_notification", AsyncMock()) as ingest, \
                patch.object(garmin_official_jobs, "run_lifecycle", AsyncMock()) as lifecycle:
            res = client.post(GARMIN_HOOK, json=body)
        assert res.status_code == 200
        ingest.assert_not_awaited()
        lifecycle.assert_awaited_once()
        db, key, entries, received_at = lifecycle.await_args.args
        assert (db, key, entries) == (admin_db, "deregistrations", [{"userId": "g1"}]) and received_at
    finally:
        _teardown()


def test_garmin_webhook_combined_body_feeds_both(garmin_token):
    from app.services import garmin_official_jobs

    body = {"activities": [{"userId": "g1", "activityId": 9}], "userPermissionsChange": [{"userId": "g1"}]}
    with patch.object(sync_router.garmin_official_ingest, "process_notification", AsyncMock()) as ingest, \
            patch.object(garmin_official_jobs, "run_lifecycle", AsyncMock()) as lifecycle:
        res = client.post(GARMIN_HOOK, json=body)
    assert res.status_code == 200
    ingest.assert_awaited_once()
    assert "userPermissionsChange" not in ingest.await_args.args[0]  # the data part only
    lifecycle.assert_awaited_once()


def test_garmin_webhook_data_only_skips_lifecycle(garmin_token):
    from app.services import garmin_official_jobs

    with patch.object(sync_router.garmin_official_ingest, "process_notification", AsyncMock()), \
            patch.object(garmin_official_jobs, "run_lifecycle", AsyncMock()) as lifecycle:
        client.post(GARMIN_HOOK, json={"activities": [{"userId": "g1", "activityId": 10}], "deregistrations": []})
    lifecycle.assert_not_awaited()


def test_garmin_webhook_lifecycle_failure_does_not_fail_ack(garmin_token, caplog):
    from app.services import garmin_official_jobs

    with patch.object(garmin_official_jobs, "run_lifecycle", AsyncMock(side_effect=RuntimeError("db down"))):
        res = client.post(GARMIN_HOOK, json={"deregistrations": [{"userId": "g7"}]})
    assert res.status_code == 200  # the stored job is the retry
    assert "deregistrations failed; will retry" in caplog.text


def test_garmin_webhook_ingest_exception_does_not_fail_ack(garmin_token):
    """A failure inside the background ingest never turns the acknowledged 200 into an error."""
    admin_db = MagicMock()
    admin_db.table.return_value.select.return_value.eq.return_value.eq.return_value.execute.side_effect = RuntimeError(
        "db exploded"
    )
    app.dependency_overrides[get_admin_db] = lambda: admin_db
    try:
        res = client.post(GARMIN_HOOK, json={"bodyComps": [{"userId": "g1", "weightInGrams": 70000}]})
        assert res.status_code == 200
    finally:
        _teardown()


@pytest.fixture(autouse=True)
def _strava_enabled(monkeypatch):
    """These tests cover the integration itself; it is off by default (STRAVA_ENABLED)."""
    from app.config import settings as _settings

    monkeypatch.setattr(_settings, "STRAVA_ENABLED", True)
