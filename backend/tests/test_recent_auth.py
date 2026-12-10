"""Account deletion needs a live GoTrue session that signed in within the last few minutes."""
from __future__ import annotations

import asyncio
import base64
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import dependencies as deps
from app.dependencies import (
    REAUTH_MAX_AGE_SECONDS,
    REAUTH_REQUIRED_DETAIL,
    get_admin_db,
    get_current_athlete,
    get_recently_authenticated_user,
    get_user_db,
    last_sign_in_timestamp,
)
from app.main import app


def _jwt(claims: dict) -> str:
    def enc(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{enc({'alg': 'ES256'})}.{enc(claims)}.sig"


def _token(signed_in_ago: float | None, sub: str = "user-1", **extra) -> str:
    now = int(time.time())
    claims = {"sub": sub, "role": "authenticated", "iat": now, "exp": now + 3600, **extra}
    if signed_in_ago is not None:
        claims["amr"] = [{"method": "password", "timestamp": int(now - signed_in_ago)}]
    return _jwt(claims)


def _db(user_id: str = "user-1", error: Exception | None = None):
    db = MagicMock()
    if error is not None:
        db.auth.get_user.side_effect = error
    else:
        db.auth.get_user.return_value = SimpleNamespace(user=SimpleNamespace(id=user_id))
    return db


def _call(token: str, db) -> object:
    return asyncio.run(get_recently_authenticated_user(credentials=SimpleNamespace(credentials=token), db=db))


# --- the dependency ------------------------------------------------------------------------


def test_last_sign_in_uses_the_newest_amr_entry():
    assert last_sign_in_timestamp({"amr": [{"method": "password", "timestamp": 10}, {"method": "otp", "timestamp": 30}]}) == 30
    assert last_sign_in_timestamp({"amr": []}) is None
    assert last_sign_in_timestamp({}) is None
    assert last_sign_in_timestamp({"amr": [{"method": "x", "timestamp": "soon"}, {"timestamp": True}]}) is None
    # iat moves with every refresh, so it never counts as a sign-in.
    assert last_sign_in_timestamp({"iat": int(time.time())}) is None


def test_fresh_sign_in_is_accepted_and_checked_with_gotrue():
    db = _db()
    user = _call(_token(30), db)
    assert user.id == "user-1"
    db.auth.get_user.assert_called_once()


def test_old_sign_in_needs_reauth():
    with pytest.raises(HTTPException) as e:
        _call(_token(REAUTH_MAX_AGE_SECONDS + 60), _db())
    assert e.value.status_code == 401 and e.value.detail == REAUTH_REQUIRED_DETAIL


def test_token_without_amr_needs_reauth():
    with pytest.raises(HTTPException) as e:
        _call(_token(None), _db())
    assert e.value.status_code == 401 and e.value.detail == REAUTH_REQUIRED_DETAIL


def test_sign_in_far_in_the_future_is_refused():
    with pytest.raises(HTTPException) as e:
        _call(_token(-3600), _db())
    assert e.value.status_code == 401


def test_signed_out_session_is_refused_even_when_fresh():
    """GoTrue refuses a token whose session was signed out; local JWT checks would not."""
    err = Exception("Session from session_id claim in JWT does not exist")
    with pytest.raises(HTTPException) as e:
        _call(_token(30), _db(error=err))
    assert e.value.status_code == 401 and e.value.detail != REAUTH_REQUIRED_DETAIL


def test_gotrue_outage_is_503_not_401():
    with pytest.raises(HTTPException) as e:
        _call(_token(30), _db(error=ConnectionError("connection refused")))
    assert e.value.status_code == 503


def test_token_for_a_different_user_is_refused():
    with pytest.raises(HTTPException) as e:
        _call(_token(30, sub="someone-else"), _db(user_id="user-1"))
    assert e.value.status_code == 401


def test_third_party_oauth_token_is_refused():
    with pytest.raises(HTTPException) as e:
        _call(_token(30, client_id="mcp-client"), _db())
    assert e.value.status_code == 403


# --- DELETE /v1/athlete ---------------------------------------------------------------------


class _Rows:
    def __init__(self, data):
        self._data = data

    def __getattr__(self, _name):
        return lambda *a, **k: self

    def execute(self):
        return SimpleNamespace(data=self._data)


def _delete(token: str, gotrue_db, athlete_user_id: str = "user-1"):
    user_db = MagicMock()
    user_db.auth = gotrue_db.auth
    user_db.table.return_value = _Rows({"user_id": athlete_user_id})
    admin_db = MagicMock()
    app.dependency_overrides[get_current_athlete] = lambda: "athlete-1"
    app.dependency_overrides[get_user_db] = lambda: user_db
    app.dependency_overrides[get_admin_db] = lambda: admin_db
    try:
        with patch("app.services.account_deletion.revoke_provider_grants", AsyncMock(return_value={})), patch(
            "app.services.account_deletion.delete_storage_objects", return_value={}
        ), patch("app.services.account_deletion.clear_account_caches", AsyncMock()):
            with TestClient(app) as client:
                res = client.delete("/v1/athlete", headers={"Authorization": f"Bearer {token}"})
    finally:
        app.dependency_overrides = {}
    return res, admin_db


def test_delete_with_a_fresh_sign_in_deletes():
    res, admin_db = _delete(_token(30), _db())
    assert res.status_code == 200, res.text
    admin_db.auth.admin.delete_user.assert_called_once_with("user-1")


def test_delete_with_an_old_sign_in_asks_to_confirm_and_deletes_nothing():
    res, admin_db = _delete(_token(REAUTH_MAX_AGE_SECONDS + 60), _db())
    assert res.status_code == 401
    assert res.json()["detail"] == REAUTH_REQUIRED_DETAIL
    admin_db.auth.admin.delete_user.assert_not_called()


def test_delete_after_sign_out_deletes_nothing():
    res, admin_db = _delete(_token(30), _db(error=Exception("Session not found")))
    assert res.status_code == 401
    admin_db.auth.admin.delete_user.assert_not_called()


def test_delete_refuses_when_athlete_and_session_users_differ():
    res, admin_db = _delete(_token(30), _db(), athlete_user_id="someone-else")
    assert res.status_code == 403
    admin_db.auth.admin.delete_user.assert_not_called()


def test_reauth_window_is_about_ten_minutes():
    assert 300 <= deps.REAUTH_MAX_AGE_SECONDS <= 900
