"""Official Garmin Connect Developer Program: PKCE connect, lifecycle webhooks, disconnect,
account-deletion deregistration, and the GARMIN_CREDENTIAL_LOGIN_ENABLED gate.

Garmin is mocked at the HTTP layer (httpx.MockTransport) for the service-level tests and
at the service-function layer for the router flows. The database is a small in-memory
stand-in for the supabase-py query builder, so the tests check the rows that end up
written, not the call chains.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import urllib.parse
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from app.dependencies import get_admin_db, get_current_athlete
from app.main import app
from app.routers import garmin_sync
from app.services import account_deletion, garmin_official, oauth_state

client = TestClient(app)

SECRET = "garmin-hook-secret"


# ---------------------------------------------------------------------------
# In-memory supabase-py stand-in
# ---------------------------------------------------------------------------


class _Query:
    def __init__(self, db: "FakeDB", table: str):
        self.db, self.table, self.op, self.payload = db, table, "select", None
        self.filters: list = []
        self.on_conflict: str | None = None
        self.single = False
        self.limit_n: int | None = None

    # builders
    def select(self, *_a, **_k):
        self.op = "select"
        return self

    def update(self, payload):
        self.op, self.payload = "update", dict(payload)
        return self

    def delete(self):
        self.op = "delete"
        return self

    def upsert(self, payload, on_conflict=None, **_k):
        self.op, self.payload, self.on_conflict = "upsert", dict(payload), on_conflict
        return self

    def insert(self, payload, **_k):
        self.op, self.payload = "insert", dict(payload)
        return self

    def eq(self, col, val):
        self.filters.append(lambda r: r.get(col) == val)
        return self

    def lt(self, col, val):
        self.filters.append(lambda r: r.get(col) is not None and str(r.get(col)) < str(val))
        return self

    def lte(self, col, val):
        self.filters.append(lambda r: r.get(col) is not None and str(r.get(col)) <= str(val))
        return self

    def in_(self, col, vals):
        vals = list(vals)
        self.filters.append(lambda r: r.get(col) in vals)
        return self

    @property
    def not_(self):
        q = self

        class _Not:
            def is_(self, col, _null):
                q.filters.append(lambda r: r.get(col) is not None)
                return q

        return _Not()

    def limit(self, n):
        self.limit_n = n
        return self

    def maybe_single(self):
        self.single = True
        return self

    def _match(self):
        return [r for r in self.db.tables.setdefault(self.table, []) if all(f(r) for f in self.filters)]

    def execute(self):
        if self.db.fail_tables.get(self.table):
            raise RuntimeError(self.db.fail_tables[self.table])
        rows = self.db.tables.setdefault(self.table, [])
        if self.op == "select":
            out = [dict(r) for r in self._match()]
            if self.limit_n is not None:
                out = out[: self.limit_n]
            if self.single:
                return SimpleNamespace(data=out[0] if out else None) if out else None
            return SimpleNamespace(data=out)
        if self.op == "update":
            hit = self._match()
            for r in hit:
                r.update(self.payload)
            return SimpleNamespace(data=[dict(r) for r in hit])
        if self.op == "delete":
            hit = self._match()
            for r in hit:
                rows.remove(r)
            return SimpleNamespace(data=[dict(r) for r in hit])
        if self.op in ("upsert", "insert"):
            for check in self.db.unique_checks.get(self.table, []):
                check(rows, self.payload)
            if self.on_conflict:
                keys = [k.strip() for k in self.on_conflict.split(",")]
                for r in rows:
                    if all(r.get(k) == self.payload.get(k) for k in keys):
                        r.update(self.payload)
                        return SimpleNamespace(data=[dict(r)])
            rows.append(dict(self.payload))
            return SimpleNamespace(data=[dict(self.payload)])
        raise AssertionError(self.op)


class _Bucket:
    def __init__(self, db):
        self.db = db

    def remove(self, paths):
        self.db.removed_objects.extend(paths)


class FakeDB:
    def __init__(self, **tables):
        self.tables: dict[str, list[dict]] = {k: [dict(r) for r in v] for k, v in tables.items()}
        self.fail_tables: dict[str, str] = {}
        self.removed_objects: list[str] = []
        self.unique_checks: dict[str, list] = {"oauth_tokens": [_unique_provider_identity]}
        self.storage = SimpleNamespace(from_=lambda _bucket: _Bucket(self))

    def table(self, name):
        return _Query(self, name)


def _unique_provider_identity(rows, payload):
    """oauth_tokens_provider_external_user_uniq (partial unique index)."""
    ext = payload.get("external_user_id")
    if not ext:
        return
    for r in rows:
        if (
            r.get("provider") == payload.get("provider")
            and r.get("external_user_id") == ext
            and r.get("athlete_id") != payload.get("athlete_id")
        ):
            raise RuntimeError('duplicate key value violates unique constraint (23505)')


def _future(hours: float = 12) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()


def _official_row(athlete_id="ath-1", garmin_user="gu-1", **over) -> dict:
    row = {
        "athlete_id": athlete_id,
        "provider": "garmin",
        "auth_method": "oauth2",
        "external_user_id": garmin_user,
        "access_token": "acc-1",
        "refresh_token": "ref-1",
        "expires_at": _future(),
        "refresh_expires_at": _future(24 * 80),
        "granted_permissions": ["ACTIVITY_EXPORT", "HEALTH_EXPORT"],
        "device_model": None,
        "refresh_lock_expires_at": "1970-01-01T00:00:00+00:00",
    }
    row.update(over)
    return row


def _garmin_data(athlete_id="ath-1") -> dict[str, list[dict]]:
    return {
        "workouts": [
            {"id": "w-g", "athlete_id": athlete_id, "source": "garmin"},
            {"id": "w-w", "athlete_id": athlete_id, "source": "whoop"},
            {"id": "w-other", "athlete_id": "someone-else", "source": "garmin"},
        ],
        "biometrics": [
            # only Garmin fields: row dropped
            {"id": "b1", "athlete_id": athlete_id, "resting_hr": 50, "metric_sources": {"resting_hr": "garmin"}, "hrv_source": None},
            # mixed: Garmin field nulled, WHOOP kept
            {"id": "b2", "athlete_id": athlete_id, "resting_hr": 51, "hrv_rmssd": 70,
             "metric_sources": {"resting_hr": "garmin", "hrv_rmssd": "whoop"}, "hrv_source": "whoop"},
            {"id": "b3", "athlete_id": athlete_id, "resting_hr": 52, "metric_sources": {"resting_hr": "whoop"}, "hrv_source": None},
        ],
        "sleep_periods": [
            {"athlete_id": athlete_id, "source": "garmin"},
            {"athlete_id": athlete_id, "source": "whoop"},
        ],
        "sleep_stage_segments": [{"athlete_id": athlete_id, "source": "garmin"}],
        "heart_rate_series": [{"athlete_id": athlete_id, "source": "garmin"}],
        "weigh_ins": [{"athlete_id": athlete_id, "source": "garmin"}, {"athlete_id": athlete_id, "source": "manual"}],
    }


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _garmin_settings(monkeypatch):
    s = garmin_official.settings
    monkeypatch.setattr(s, "GARMIN_CONSUMER_KEY", "client-123")
    monkeypatch.setattr(s, "GARMIN_CONSUMER_SECRET", "secret-456")
    monkeypatch.setattr(s, "GARMIN_WEBHOOK_SECRET", SECRET)
    monkeypatch.setattr(s, "GARMIN_CREDENTIAL_LOGIN_ENABLED", False)
    monkeypatch.setattr(s, "APP_ENV", "development")
    monkeypatch.setattr(s, "APP_BASE_URL", "https://api.example.test")
    # No Redis: PKCE verifiers, state nonces and pending links use the in-process paths.
    monkeypatch.setattr(garmin_official, "get_redis", lambda: None)
    monkeypatch.setattr(oauth_state, "get_redis", lambda: None)
    garmin_official._pending_verifiers.clear()
    # The purge recomputes PMC/strain and drops caches; not what these tests are about.
    monkeypatch.setattr(garmin_official, "_after_purge", AsyncMock())
    yield
    app.dependency_overrides = {}


def _as(athlete_id: str, db: FakeDB | None = None):
    app.dependency_overrides[get_current_athlete] = lambda: athlete_id
    if db is not None:
        app.dependency_overrides[get_admin_db] = lambda: db


def _mock_garmin(handler):
    """Route every httpx.AsyncClient in garmin_official through `handler`."""
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    return patch.object(garmin_official.httpx, "AsyncClient", factory)


# ---------------------------------------------------------------------------
# PKCE + HTTP layer
# ---------------------------------------------------------------------------


def test_code_challenge_matches_rfc7636_vector():
    assert (
        garmin_official.code_challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk")
        == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    )


def test_code_verifier_is_rfc7636_shaped():
    v = garmin_official.new_code_verifier()
    assert 43 <= len(v) <= 128 and re.fullmatch(r"[A-Za-z0-9\-._~]+", v)


def test_pkce_store_is_single_use():
    async def run():
        await garmin_official.store_pkce("n1", "verifier-x", "2026-12-31T00:00:00+00:00")
        assert await garmin_official.take_pkce("n1") == ("verifier-x", "2026-12-31T00:00:00+00:00")
        with pytest.raises(garmin_official.GarminPkceUnavailable):
            await garmin_official.take_pkce("n1")

    asyncio.run(run())


def test_pkce_store_refuses_without_redis_in_production(monkeypatch):
    monkeypatch.setattr(garmin_official.settings, "APP_ENV", "production")
    with pytest.raises(garmin_official.GarminPkceUnavailable):
        asyncio.run(garmin_official.store_pkce("n2", "v", "t"))


def test_exchange_code_posts_pkce_form_to_garmin_token_endpoint():
    seen = {}

    def handler(req: httpx.Request):
        seen["url"] = str(req.url)
        seen["form"] = dict(urllib.parse.parse_qsl(req.content.decode()))
        return httpx.Response(200, json={
            "access_token": "AT", "expires_in": 86400, "token_type": "bearer",
            "refresh_token": "RT", "refresh_token_expires_in": 7775998,
        })

    with _mock_garmin(handler):
        data = asyncio.run(garmin_official.exchange_code("the-code", "the-verifier"))
    assert seen["url"] == "https://connectapi.garmin.com/di-oauth2-service/oauth/token"
    assert seen["form"] == {
        "grant_type": "authorization_code",
        "code": "the-code",
        "code_verifier": "the-verifier",
        "redirect_uri": "https://api.example.test/v1/sync/oauth/garmin/callback",
        "client_id": "client-123",
        "client_secret": "secret-456",
    }
    fields = garmin_official.token_fields(data)
    assert fields["access_token"] == "AT" and fields["refresh_token"] == "RT"
    assert fields["expires_at"] and fields["refresh_expires_at"]


def test_token_endpoint_rejection_is_revoked():
    with _mock_garmin(lambda req: httpx.Response(400, json={"error": "invalid_grant"})):
        with pytest.raises(garmin_official.GarminTokenRevoked):
            asyncio.run(garmin_official.refresh_tokens("old"))


def test_user_id_permissions_and_deregistration_calls():
    calls = []

    def handler(req: httpx.Request):
        calls.append((req.method, req.url.path, req.headers.get("authorization")))
        if req.url.path.endswith("/user/id"):
            return httpx.Response(200, json={"userId": "d3315b"})
        if req.url.path.endswith("/user/permissions"):
            return httpx.Response(200, json=["ACTIVITY_EXPORT", "health_export"])
        if req.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(500)

    async def run():
        return (
            await garmin_official.fetch_user_id("AT"),
            await garmin_official.fetch_permissions("AT"),
            await garmin_official.delete_registration("AT"),
        )

    with _mock_garmin(handler):
        uid, perms, ok = asyncio.run(run())
    assert (uid, perms, ok) == ("d3315b", ["ACTIVITY_EXPORT", "HEALTH_EXPORT"], True)
    assert calls == [
        ("GET", "/wellness-api/rest/user/id", "Bearer AT"),
        ("GET", "/wellness-api/rest/user/permissions", "Bearer AT"),
        ("DELETE", "/wellness-api/rest/user/registration", "Bearer AT"),
    ]


def test_deregistration_failure_is_reported():
    with _mock_garmin(lambda req: httpx.Response(503)):
        assert asyncio.run(garmin_official.delete_registration("AT")) is False


def test_expired_access_token_is_refreshed_and_rotated():
    db = FakeDB(oauth_tokens=[_official_row(expires_at=(datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat())])

    def handler(req):
        form = dict(urllib.parse.parse_qsl(req.content.decode()))
        assert form["grant_type"] == "refresh_token" and form["refresh_token"] == "ref-1"
        return httpx.Response(200, json={"access_token": "acc-2", "refresh_token": "ref-2", "expires_in": 86400,
                                         "refresh_token_expires_in": 7775998})

    with _mock_garmin(handler):
        token = asyncio.run(garmin_official.get_valid_access_token(db, "ath-1"))
    assert token == "acc-2"
    row = db.tables["oauth_tokens"][0]
    assert row["access_token"] == "acc-2" and row["refresh_token"] == "ref-2"
    assert row["refresh_lock_expires_at"] <= datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Connect flow through the app
# ---------------------------------------------------------------------------


def test_authorize_requires_consent_and_configuration(monkeypatch):
    _as("ath-1")
    assert client.get("/v1/sync/oauth/garmin/authorize", params={"json_url": "true"}).status_code == 400
    monkeypatch.setattr(garmin_official.settings, "GARMIN_CONSUMER_KEY", None)
    res = client.get("/v1/sync/oauth/garmin/authorize", params={"json_url": "true", "consent": "true"})
    assert res.status_code == 503


def test_full_pkce_connect_flow_links_official_garmin():
    db = FakeDB(oauth_tokens=[])
    _as("ath-1", db)

    res = client.get("/v1/sync/oauth/garmin/authorize", params={"json_url": "true", "consent": "true"})
    assert res.status_code == 200
    url = urllib.parse.urlparse(res.json()["url"])
    q = dict(urllib.parse.parse_qsl(url.query))
    assert f"{url.scheme}://{url.netloc}{url.path}" == "https://connect.garmin.com/oauth2Confirm"
    assert q["response_type"] == "code" and q["client_id"] == "client-123"
    assert q["code_challenge_method"] == "S256"
    assert q["redirect_uri"] == "https://api.example.test/v1/sync/oauth/garmin/callback"

    async def fake_exchange(code, verifier):
        # The callback must present the verifier whose S256 hash was sent to Garmin.
        assert code == "auth-code"
        digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        assert digest == q["code_challenge"]
        return {"access_token": "AT", "refresh_token": "RT", "expires_in": 86400, "refresh_token_expires_in": 7775998}

    with patch.object(garmin_official, "exchange_code", fake_exchange), \
         patch.object(garmin_official, "fetch_user_id", AsyncMock(return_value="gu-77")), \
         patch.object(garmin_official, "fetch_permissions", AsyncMock(return_value=["ACTIVITY_EXPORT"])):
        cb = client.get(
            "/v1/sync/oauth/garmin/callback",
            params={"code": "auth-code", "state": q["state"]},
            follow_redirects=False,
        )
    assert cb.status_code == 200 and b"Garmin approved" in cb.content
    result = re.search(r"result=([A-Za-z0-9_\-]+)", cb.text).group(1)
    assert db.tables["oauth_tokens"] == []  # nothing linked until the signed-in app confirms

    # The state is single use.
    replay = client.get("/v1/sync/oauth/garmin/callback", params={"code": "auth-code", "state": q["state"]})
    assert replay.status_code == 400

    done = client.post("/v1/sync/oauth/garmin/complete", json={"result": result})
    assert done.status_code == 200, done.text
    [row] = db.tables["oauth_tokens"]
    assert row["athlete_id"] == "ath-1" and row["provider"] == "garmin"
    assert row["auth_method"] == "oauth2" and row["external_user_id"] == "gu-77"
    assert row["access_token"] == "AT" and row["refresh_token"] == "RT"
    assert row["granted_permissions"] == ["ACTIVITY_EXPORT"]
    assert row["consented_at"] and row["consent_version"] == garmin_official.CONSENT_VERSION

    status = client.get("/v1/sync/garmin/connection").json()
    assert status["connected"] is True and status["auth_method"] == "oauth2"
    assert status["official_available"] is True and status["credential_login_enabled"] is False
    assert "access_token" not in json.dumps(status) and "AT" not in json.dumps(status)


def test_callback_tokens_are_encrypted_at_rest(monkeypatch):
    from cryptography.fernet import Fernet

    from app.services import token_crypto

    monkeypatch.setattr(token_crypto.settings, "OAUTH_TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    token_crypto._fernet.cache_clear()
    row = garmin_official.link_row("ath-1", {"garmin_user_id": "gu", "access_token": "AT", "refresh_token": "RT"})
    assert row["access_token"].startswith("gAAAAA") and row["refresh_token"].startswith("gAAAAA")
    assert token_crypto.decrypt_token(row["access_token"]) == "AT"


def test_complete_from_another_account_is_refused():
    db = FakeDB(oauth_tokens=[])
    code = asyncio.run(oauth_state.stash_pending_link("ath-1", "garmin", {"garmin_user_id": "gu", "access_token": "AT"}))
    _as("intruder", db)
    assert client.post("/v1/sync/oauth/garmin/complete", json={"result": code}).status_code == 403
    assert db.tables["oauth_tokens"] == []


def test_complete_garmin_account_linked_elsewhere_is_409():
    db = FakeDB(oauth_tokens=[_official_row(athlete_id="other", garmin_user="gu-1")])
    code = asyncio.run(oauth_state.stash_pending_link("ath-1", "garmin", {"garmin_user_id": "gu-1", "access_token": "AT"}))
    _as("ath-1", db)
    assert client.post("/v1/sync/oauth/garmin/complete", json={"result": code}).status_code == 409


def test_callback_cancelled_by_user_links_nothing():
    res = client.get("/v1/sync/oauth/garmin/callback", params={"error": "access_denied"})
    assert res.status_code == 200 and res.json()["status"] == "error"


# ---------------------------------------------------------------------------
# Disconnect
# ---------------------------------------------------------------------------


def test_disconnect_official_deregisters_and_purges():
    db = FakeDB(oauth_tokens=[_official_row()], **_garmin_data())
    _as("ath-1", db)
    with patch.object(garmin_official, "delete_registration", AsyncMock(return_value=True)) as dereg:
        res = client.delete("/v1/sync/garmin")
    assert res.status_code == 200 and res.json()["deregistered"] is True
    dereg.assert_awaited_once_with("acc-1")
    assert db.tables["oauth_tokens"] == []
    assert [w["id"] for w in db.tables["workouts"]] == ["w-w", "w-other"]
    assert db.removed_objects == ["ath-1/w-g.json.gz"]
    bio = {b["id"]: b for b in db.tables["biometrics"]}
    assert "b1" not in bio
    assert bio["b2"]["resting_hr"] is None and bio["b2"]["hrv_rmssd"] == 70
    assert bio["b2"]["metric_sources"] == {"hrv_rmssd": "whoop"}
    assert bio["b3"]["resting_hr"] == 52
    for t in ("sleep_periods", "sleep_stage_segments", "heart_rate_series", "weigh_ins"):
        assert all(r["source"] != "garmin" for r in db.tables[t])
    assert len(db.tables["sleep_periods"]) == 1 and len(db.tables["weigh_ins"]) == 1


def test_disconnect_credential_session_keeps_data_and_skips_garmin():
    row = _official_row(auth_method="credential", refresh_token=None)
    db = FakeDB(oauth_tokens=[row], **_garmin_data())
    _as("ath-1", db)
    with patch.object(garmin_official, "delete_registration", AsyncMock()) as dereg:
        res = client.delete("/v1/sync/garmin")
    assert res.status_code == 200
    dereg.assert_not_awaited()
    assert db.tables["oauth_tokens"] == []
    assert any(w["source"] == "garmin" for w in db.tables["workouts"])


def test_account_deletion_deregisters_official_garmin():
    db = FakeDB(oauth_tokens=[_official_row()])
    with patch.object(garmin_official, "delete_registration", AsyncMock(return_value=True)) as dereg, \
         patch.object(account_deletion.httpx, "AsyncClient") as http:
        http.return_value.__aenter__.return_value = AsyncMock()
        out = asyncio.run(account_deletion.revoke_provider_grants(db, "ath-1"))
    assert out == {"garmin": True}
    dereg.assert_awaited_once_with("acc-1")


# ---------------------------------------------------------------------------
# Lifecycle webhooks
# ---------------------------------------------------------------------------


def test_lifecycle_webhooks_need_the_path_secret(monkeypatch):
    db = FakeDB(oauth_tokens=[_official_row()])
    app.dependency_overrides[get_admin_db] = lambda: db
    body = {"deregistrations": [{"userId": "gu-1"}]}
    assert client.post("/v1/sync/garmin/webhook/deregistrations/wrong", json=body).status_code == 404
    monkeypatch.setattr(garmin_official.settings, "GARMIN_WEBHOOK_SECRET", None)
    assert client.post(f"/v1/sync/garmin/webhook/deregistrations/{SECRET}", json=body).status_code == 404
    assert len(db.tables["oauth_tokens"]) == 1


def test_lifecycle_path_token_replaces_the_signing_secret_in_the_url(monkeypatch):
    """With GARMIN_LIFECYCLE_PATH_TOKEN set, only it opens the lifecycle routes: the HMAC
    signing secret no longer works as a path token."""
    monkeypatch.setattr(garmin_official.settings, "GARMIN_LIFECYCLE_PATH_TOKEN", "lifecycle-token")
    db = FakeDB(oauth_tokens=[_official_row()])
    app.dependency_overrides[get_admin_db] = lambda: db
    body = {"userPermissionsChange": [{"userId": "gu-1", "permissions": ["ACTIVITY_EXPORT"]}]}
    for kind in ("deregistrations", "user-permissions"):
        assert client.post(f"/v1/sync/garmin/webhook/{kind}/{SECRET}", json=body).status_code == 404
        assert client.post(f"/v1/sync/garmin/webhook/{kind}/lifecycle-token-x", json=body).status_code == 404
    assert client.post("/v1/sync/garmin/webhook/user-permissions/lifecycle-token", json=body).status_code == 200
    dereg = {"deregistrations": [{"userId": "gu-1"}]}
    assert client.post("/v1/sync/garmin/webhook/deregistrations/lifecycle-token", json=dereg).status_code == 200
    assert db.tables["oauth_tokens"] == []


def test_lifecycle_path_token_works_without_the_signing_secret(monkeypatch):
    monkeypatch.setattr(garmin_official.settings, "GARMIN_LIFECYCLE_PATH_TOKEN", "lifecycle-token")
    monkeypatch.setattr(garmin_official.settings, "GARMIN_WEBHOOK_SECRET", None)
    db = FakeDB(oauth_tokens=[_official_row()])
    app.dependency_overrides[get_admin_db] = lambda: db
    dereg = {"deregistrations": [{"userId": "gu-1"}]}
    assert client.post("/v1/sync/garmin/webhook/deregistrations/lifecycle-token", json=dereg).status_code == 200


def test_deregistration_webhook_deletes_tokens_and_purges():
    db = FakeDB(
        oauth_tokens=[_official_row(), _official_row(athlete_id="ath-2", garmin_user="gu-2")],
        **_garmin_data(),
    )
    app.dependency_overrides[get_admin_db] = lambda: db
    body = {"deregistrations": [{"userId": "gu-1", "userAccessToken": "x"}, {"userId": "unknown"}]}
    with patch.object(garmin_official, "delete_registration", AsyncMock()) as dereg:
        res = client.post(f"/v1/sync/garmin/webhook/deregistrations/{SECRET}", json=body)
    assert res.status_code == 200
    dereg.assert_not_awaited()  # Garmin already dropped it
    assert [r["athlete_id"] for r in db.tables["oauth_tokens"]] == ["ath-2"]
    assert not any(w["source"] == "garmin" and w["athlete_id"] == "ath-1" for w in db.tables["workouts"])


def test_deregistration_webhook_ignores_credential_sessions():
    db = FakeDB(oauth_tokens=[_official_row(auth_method="credential")])
    app.dependency_overrides[get_admin_db] = lambda: db
    res = client.post(f"/v1/sync/garmin/webhook/deregistrations/{SECRET}", json={"deregistrations": [{"userId": "gu-1"}]})
    assert res.status_code == 200 and len(db.tables["oauth_tokens"]) == 1


def test_lifecycle_webhook_bad_json_and_failures():
    db = FakeDB(oauth_tokens=[_official_row()])
    app.dependency_overrides[get_admin_db] = lambda: db
    url = f"/v1/sync/garmin/webhook/deregistrations/{SECRET}"
    assert client.post(url, content=b"not json", headers={"content-type": "application/json"}).status_code == 400
    db.fail_tables["oauth_tokens"] = "db down"
    assert client.post(url, json={"deregistrations": [{"userId": "gu-1"}]}).status_code == 500


def test_permission_change_drops_health_data_only():
    db = FakeDB(oauth_tokens=[_official_row()], **_garmin_data())
    app.dependency_overrides[get_admin_db] = lambda: db
    body = {"userPermissionsChange": [{"userId": "gu-1", "permissions": ["ACTIVITY_EXPORT"]}]}
    # Garmin's own permissions endpoint is authoritative.
    with patch.object(garmin_official, "fetch_permissions", AsyncMock(return_value=["ACTIVITY_EXPORT"])):
        res = client.post(f"/v1/sync/garmin/webhook/user-permissions/{SECRET}", json=body)
    assert res.status_code == 200
    [row] = db.tables["oauth_tokens"]
    assert row["granted_permissions"] == ["ACTIVITY_EXPORT"]
    assert any(w["id"] == "w-g" for w in db.tables["workouts"])  # activities kept
    assert all(r["source"] != "garmin" for r in db.tables["sleep_periods"])  # health purged
    assert "b1" not in {b["id"] for b in db.tables["biometrics"]}


def test_permission_change_with_nothing_left_disconnects():
    db = FakeDB(oauth_tokens=[_official_row()], **_garmin_data())
    app.dependency_overrides[get_admin_db] = lambda: db
    body = {"userPermissionsChange": [{"userId": "gu-1", "permissions": []}]}
    with patch.object(garmin_official, "fetch_permissions", AsyncMock(return_value=["WORKOUT_IMPORT"])), \
         patch.object(garmin_official, "delete_registration", AsyncMock(return_value=True)) as dereg:
        res = client.post(f"/v1/sync/garmin/webhook/user-permissions/{SECRET}", json=body)
    assert res.status_code == 200
    dereg.assert_awaited_once()
    assert db.tables["oauth_tokens"] == []
    assert not any(w["source"] == "garmin" and w["athlete_id"] == "ath-1" for w in db.tables["workouts"])


def test_permission_change_falls_back_to_notification_when_garmin_unreachable():
    db = FakeDB(oauth_tokens=[_official_row()], **_garmin_data())
    body = {"userPermissionsChange": [{"userId": "gu-1", "permissions": ["HEALTH_EXPORT"]}]}
    with patch.object(garmin_official, "fetch_permissions",
                      AsyncMock(side_effect=garmin_official.GarminOfficialError("down"))):
        out = asyncio.run(garmin_official.handle_lifecycle_payload(db, body))
    assert out == {"deregistrations": 0, "userPermissionsChange": 1}
    assert db.tables["oauth_tokens"][0]["granted_permissions"] == ["HEALTH_EXPORT"]
    assert not any(w["id"] == "w-g" for w in db.tables["workouts"])  # activities purged


def test_record_device_model_for_attribution():
    db = FakeDB(oauth_tokens=[_official_row()])
    garmin_official.record_device_model(db, "gu-1", "  Forerunner 965 ")
    assert db.tables["oauth_tokens"][0]["device_model"] == "Forerunner 965"
    assert garmin_official.connection_summary(db.tables["oauth_tokens"][0])["device_model"] == "Forerunner 965"


def test_unknown_device_is_no_device():
    # Garmin names manually entered activities' device "unknown": attribution says "Garmin".
    db = FakeDB(oauth_tokens=[_official_row()])
    garmin_official.record_device_model(db, "gu-1", "Unknown")
    assert db.tables["oauth_tokens"][0].get("device_model") is None
    assert garmin_official.connection_summary({"auth_method": "oauth2", "device_model": "unknown"})["device_model"] is None
    assert garmin_official.clean_device_name("  fenix 8 ") == "fenix 8"


# ---------------------------------------------------------------------------
# GARMIN_CREDENTIAL_LOGIN_ENABLED gate (unofficial garminconnect login)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path,body",
    [
        ("/v1/sync/garmin/connect", {"username": "u@example.com", "password": "pw"}),
        ("/v1/sync/garmin/connect/mfa", {"state_token": "s", "mfa_code": "123456"}),
        ("/v1/sync/garmin/backfill", None),
    ],
)
def test_credential_routes_are_404_by_default(path, body):
    _as("ath-1", FakeDB())
    with patch.object(garmin_sync.garmin_service, "login") as login:
        res = client.post(path, json=body) if body else client.post(path)
    assert res.status_code == 404
    login.assert_not_called()


def test_credential_login_available_when_enabled(monkeypatch):
    monkeypatch.setattr(garmin_sync.settings, "GARMIN_CREDENTIAL_LOGIN_ENABLED", True)
    _as("ath-1", FakeDB())
    with patch.object(garmin_sync.garmin_service, "login",
                      side_effect=garmin_sync.garmin_service.GarminAuthError("bad")):
        res = client.post("/v1/sync/garmin/connect", json={"username": "u", "password": "p"})
    assert res.status_code == 401
    assert client.get("/v1/sync/garmin/connection").json()["credential_login_enabled"] is True


def test_poll_loop_not_started_when_credential_login_disabled(monkeypatch):
    from app import main

    spawned = []
    monkeypatch.setattr(main.settings, "BACKGROUND_LOOPS_ENABLED", True)
    monkeypatch.setattr(main, "_spawn", lambda coro, **_k: (spawned.append(coro), coro.close()))
    asyncio.run(main.start_garmin_poll_loop())
    assert spawned == []
    monkeypatch.setattr(main.settings, "GARMIN_CREDENTIAL_LOGIN_ENABLED", True)
    asyncio.run(main.start_garmin_poll_loop())
    assert len(spawned) == 1


def test_connect_failure_log_omits_exception_text(monkeypatch, caplog):
    monkeypatch.setattr(garmin_sync.settings, "GARMIN_CREDENTIAL_LOGIN_ENABLED", True)
    _as("ath-1", FakeDB())
    with patch.object(garmin_sync.garmin_service, "login",
                      side_effect=RuntimeError("login failed for runner@example.com")):
        res = client.post("/v1/sync/garmin/connect", json={"username": "runner@example.com", "password": "p"})
    assert res.status_code == 502
    text = "\n".join(r.getMessage() + str(r.exc_info or "") for r in caplog.records)
    assert "runner@example.com" not in text
    assert "RuntimeError" in text


# ---------------------------------------------------------------------------
# Failure modes (review follow-ups)
# ---------------------------------------------------------------------------


def test_token_fields_never_leave_expiry_null():
    f = garmin_official.token_fields({"access_token": "A"}, "R", "2027-03-01T00:00:00+00:00")
    assert f["expires_at"] and f["refresh_token"] == "R"
    assert f["refresh_expires_at"] == "2027-03-01T00:00:00+00:00"  # kept: refresh token not rotated


def test_refresh_uses_token_rotated_by_another_replica():
    """Replica B read ref-1, replica A rotated it to ref-2 before B claimed: B must not
    spend ref-1 (Garmin would reject it, which looks like a revoked grant)."""
    db = FakeDB(oauth_tokens=[_official_row(access_token="acc-2", refresh_token="ref-2")])
    with patch.object(garmin_official, "refresh_tokens", AsyncMock()) as refresh:
        fields = asyncio.run(garmin_official._claim_and_refresh(db, "ath-1", "ref-1"))
    refresh.assert_not_awaited()
    assert fields["access_token"] == "acc-2"
    assert db.tables["oauth_tokens"][0]["refresh_lock_expires_at"] <= datetime.now(timezone.utc).isoformat()


def test_refresh_sweep_disconnects_only_a_really_revoked_grant():
    expired = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    db = FakeDB(oauth_tokens=[_official_row(expires_at=expired)], **_garmin_data())
    with patch.object(garmin_official, "refresh_tokens",
                      AsyncMock(side_effect=garmin_official.GarminTokenRevoked("400"))):
        asyncio.run(garmin_official.refresh_expiring_tokens(db))
    assert db.tables["oauth_tokens"] == []
    assert not any(w["source"] == "garmin" and w["athlete_id"] == "ath-1" for w in db.tables["workouts"])


def test_refresh_sweep_keeps_connection_on_transient_error():
    expired = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    db = FakeDB(oauth_tokens=[_official_row(expires_at=expired)])
    with patch.object(garmin_official, "refresh_tokens",
                      AsyncMock(side_effect=garmin_official.GarminOfficialError("503"))):
        assert asyncio.run(garmin_official.refresh_expiring_tokens(db)) == 0
    assert len(db.tables["oauth_tokens"]) == 1


def test_permission_change_with_unknown_permissions_is_retried_not_purged():
    db = FakeDB(oauth_tokens=[_official_row()], **_garmin_data())
    app.dependency_overrides[get_admin_db] = lambda: db
    with patch.object(garmin_official, "fetch_permissions",
                      AsyncMock(side_effect=garmin_official.GarminOfficialError("timeout"))):
        res = client.post(f"/v1/sync/garmin/webhook/user-permissions/{SECRET}",
                          json={"userPermissionsChange": [{"userId": "gu-1"}]})
    assert res.status_code == 500  # Garmin redelivers
    assert len(db.tables["oauth_tokens"]) == 1
    assert any(w["id"] == "w-g" for w in db.tables["workouts"])


def test_deregistration_401_is_not_success_and_is_retried_after_refresh():
    db = FakeDB(oauth_tokens=[_official_row()])
    calls = []

    async def fake_delete(token):
        calls.append(token)
        if token == "acc-1":
            raise garmin_official.GarminTokenRevoked("401")
        return True

    with patch.object(garmin_official, "delete_registration", fake_delete), \
         patch.object(garmin_official, "refresh_tokens",
                      AsyncMock(return_value={"access_token": "acc-2", "refresh_token": "ref-2", "expires_in": 86400})):
        assert asyncio.run(garmin_official.deregister(db, "ath-1")) is True
    assert calls == ["acc-1", "acc-2"]


def test_delete_registration_maps_status_codes():
    with _mock_garmin(lambda req: httpx.Response(404)):
        assert asyncio.run(garmin_official.delete_registration("AT")) is True
    with _mock_garmin(lambda req: httpx.Response(401)):
        with pytest.raises(garmin_official.GarminTokenRevoked):
            asyncio.run(garmin_official.delete_registration("AT"))


def test_user_disconnect_keeps_everything_when_garmin_does_not_confirm():
    db = FakeDB(oauth_tokens=[_official_row()], **_garmin_data())
    _as("ath-1", db)
    with patch.object(garmin_official, "delete_registration", AsyncMock(return_value=False)):
        res = client.delete("/v1/sync/garmin")
    assert res.status_code == 502 and "Garmin Connect" in res.json()["detail"]
    assert db.tables["oauth_tokens"][0]["access_token"] == "acc-1"
    assert any(w["id"] == "w-g" for w in db.tables["workouts"])


def test_purge_failure_keeps_row_for_retry_without_calling_garmin_again():
    db = FakeDB(oauth_tokens=[_official_row()], **_garmin_data())
    db.fail_tables["biometrics"] = "db blip"
    with patch.object(garmin_official, "delete_registration", AsyncMock(return_value=True)) as dereg:
        with pytest.raises(RuntimeError):
            asyncio.run(garmin_official.disconnect(db, "ath-1"))
        [row] = db.tables["oauth_tokens"]
        assert row["access_token"] == "" and row["refresh_token"] is None  # blanked once deregistered
        del db.fail_tables["biometrics"]
        asyncio.run(garmin_official.disconnect(db, "ath-1"))
    assert dereg.await_count == 1
    assert db.tables["oauth_tokens"] == []
    assert "b1" not in {b["id"] for b in db.tables["biometrics"]}


def test_callback_stores_unknown_permissions_as_null():
    db = FakeDB(oauth_tokens=[])
    _as("ath-1", db)
    url = client.get("/v1/sync/oauth/garmin/authorize", params={"json_url": "true", "consent": "true"}).json()["url"]
    state = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(url).query))["state"]
    with patch.object(garmin_official, "exchange_code", AsyncMock(return_value={"access_token": "AT", "refresh_token": "RT"})), \
         patch.object(garmin_official, "fetch_user_id", AsyncMock(return_value="gu-9")), \
         patch.object(garmin_official, "fetch_permissions",
                      AsyncMock(side_effect=garmin_official.GarminOfficialError("503"))):
        cb = client.get("/v1/sync/oauth/garmin/callback", params={"code": "c", "state": state})
    result = re.search(r"result=([A-Za-z0-9_\-]+)", cb.text).group(1)
    assert client.post("/v1/sync/oauth/garmin/complete", json={"result": result}).status_code == 200
    assert db.tables["oauth_tokens"][0]["granted_permissions"] is None
    assert client.get("/v1/sync/garmin/connection").json()["permissions"] == []
