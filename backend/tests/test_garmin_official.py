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
        self.order_col: str | None = None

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

    def neq(self, col, val):
        self.filters.append(lambda r: r.get(col) != val)
        return self

    def is_(self, col, val):
        assert val == "null"
        self.filters.append(lambda r: r.get(col) is None)
        return self

    def lt(self, col, val):
        self.filters.append(lambda r: r.get(col) is not None and str(r.get(col)) < str(val))
        return self

    def lte(self, col, val):
        self.filters.append(lambda r: r.get(col) is not None and str(r.get(col)) <= str(val))
        return self

    def gte(self, col, val):
        self.filters.append(lambda r: r.get(col) is not None and str(r.get(col)) >= str(val))
        return self

    def gt(self, col, val):
        self.filters.append(lambda r: r.get(col) is not None and str(r.get(col)) > str(val))
        return self

    def order(self, col=None, *_a, **_k):
        self.order_col = col
        return self

    def or_(self, expr):
        """PostgREST or=(...) for the forms the code uses: col.eq.val, col.not.is.null,
        json_col->key.not.is.null."""
        tests = []
        for part in expr.split(","):
            if part.endswith(".not.is.null"):
                col = part[: -len(".not.is.null")]
                if "->" in col:
                    c, k = col.split("->", 1)
                    tests.append(lambda r, c=c, k=k: isinstance(r.get(c), dict) and r[c].get(k) is not None)
                else:
                    tests.append(lambda r, col=col: r.get(col) is not None)
            else:
                col, _op, val = part.split(".", 2)
                tests.append(lambda r, col=col, val=val: str(r.get(col)) == val)
        self.filters.append(lambda r: any(t(r) for t in tests))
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
            if self.order_col:
                out.sort(key=lambda r: str(r.get(self.order_col)))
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


class FakeRedis:
    """Async redis stand-in shared by simulated replicas: SET NX EX, GET, DEL and the two
    compare-token lease scripts garmin_official uses."""

    def __init__(self):
        self.kv: dict[str, str] = {}
        self.fail = False

    def _check(self):
        if self.fail:
            raise ConnectionError("redis down")

    async def set(self, key, value, nx=False, ex=None, **_k):
        self._check()
        if nx and key in self.kv:
            return None
        self.kv[key] = value
        return True

    async def get(self, key):
        self._check()
        return self.kv.get(key)

    async def delete(self, key):
        self._check()
        return 1 if self.kv.pop(key, None) is not None else 0

    async def eval(self, script, _numkeys, key, token, *args):
        self._check()
        if self.kv.get(key) != token:
            return 0
        if script == garmin_official._LEASE_RELEASE_LUA:
            del self.kv[key]
        return 1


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
            {"id": "w-g", "athlete_id": athlete_id, "source": "garmin", "source_ids": {"garmin": "1"}},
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


@pytest.fixture
def fake_redis(monkeypatch):
    r = FakeRedis()
    monkeypatch.setattr(garmin_official, "get_redis", lambda: r)
    return r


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
            "access_token": "AT", "expires_in": 3600, "token_type": "bearer",
            "refresh_token": "RT", "refresh_token_expires_in": 5000000,
        })

    with _mock_garmin(handler):
        data = asyncio.run(garmin_official.exchange_code("the-code", "the-verifier"))
    assert seen["url"] == "https://diauth.garmin.com/di-oauth2-service/oauth/token"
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
            return httpx.Response(200, json={"userId": "user-abc"})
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
    assert (uid, perms, ok) == ("user-abc", ["ACTIVITY_EXPORT", "HEALTH_EXPORT"], True)
    assert calls == [
        ("GET", "/partner-gateway/rest/user/id", "Bearer AT"),
        ("GET", "/partner-gateway/rest/user/permissions", "Bearer AT"),
        ("DELETE", "/partner-gateway/rest/user/registration", "Bearer AT"),
    ]


def test_deregistration_failure_is_reported():
    with _mock_garmin(lambda req: httpx.Response(503)):
        assert asyncio.run(garmin_official.delete_registration("AT")) is False


def test_expired_access_token_is_refreshed_and_rotated():
    db = FakeDB(oauth_tokens=[_official_row(expires_at=(datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat())])

    def handler(req):
        form = dict(urllib.parse.parse_qsl(req.content.decode()))
        assert form["grant_type"] == "refresh_token" and form["refresh_token"] == "ref-1"
        return httpx.Response(200, json={"access_token": "acc-2", "refresh_token": "ref-2", "expires_in": 3600,
                                         "refresh_token_expires_in": 5000000})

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
        return {"access_token": "AT", "refresh_token": "RT", "expires_in": 3600, "refresh_token_expires_in": 5000000}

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
    replay = client.get("/v1/sync/oauth/garmin/callback", params={"code": "auth-code", "state": q["state"]},
                        follow_redirects=False)
    assert "result=" not in replay.text and "result=" not in replay.headers.get("location", "")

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
    db = FakeDB(oauth_tokens=[])
    app.dependency_overrides[get_admin_db] = lambda: db
    res = client.get("/v1/sync/oauth/garmin/callback", params={"error": "access_denied"}, follow_redirects=False)
    assert "application/json" not in res.headers.get("content-type", "")
    assert db.tables["oauth_tokens"] == []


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
    # Processing fails after Garmin got its 200: the queued job stays for the retry loop.
    db.fail_tables["oauth_tokens"] = "db down"
    assert client.post(url, json={"deregistrations": [{"userId": "gu-1", "userAccessToken": "t"}]}).status_code == 200
    [job] = db.tables["garmin_webhook_jobs"]
    assert job["kind"] == "lifecycle"
    assert job["payload"]["entries"] == [{"userId": "gu-1"}]  # no token kept
    assert job["payload"]["key"] == "deregistrations" and job["payload"]["received_at"]
    assert "account_cleanup_jobs" not in db.tables  # old replicas never see it
    # The retry (garmin_official_jobs) finishes it once the database is back.
    from app.services import garmin_official_jobs

    del db.fail_tables["oauth_tokens"]
    assert asyncio.run(garmin_official_jobs._run_webhook_job(db, job)) is None
    assert db.tables["oauth_tokens"] == []


def test_lifecycle_webhook_processes_inline_when_the_queue_is_down():
    db = FakeDB(oauth_tokens=[_official_row()])
    app.dependency_overrides[get_admin_db] = lambda: db
    url = f"/v1/sync/garmin/webhook/deregistrations/{SECRET}"
    db.fail_tables["garmin_webhook_jobs"] = "queue down"
    db.fail_tables["oauth_tokens"] = "db down"
    assert client.post(url, json={"deregistrations": [{"userId": "gu-1"}]}).status_code == 500  # Garmin redelivers
    del db.fail_tables["oauth_tokens"]
    assert client.post(url, json={"deregistrations": [{"userId": "gu-1"}]}).status_code == 200
    assert db.tables["oauth_tokens"] == []


def test_lifecycle_webhook_queues_before_processing_and_clears_the_job():
    db = FakeDB(oauth_tokens=[_official_row()], **_garmin_data())
    app.dependency_overrides[get_admin_db] = lambda: db
    queued_when_processed = []
    real = garmin_official.handle_deregistrations

    async def spy(db_, entries, **kw):
        # Processing runs as a background task after the response, with the job already
        # durable, so a crash mid-way leaves the retry behind.
        queued_when_processed.append(len(db_.tables.get("garmin_webhook_jobs", [])))
        return await real(db_, entries, **kw)

    with patch.object(garmin_official, "handle_deregistrations", spy):
        res = client.post(f"/v1/sync/garmin/webhook/deregistrations/{SECRET}", json={"deregistrations": [{"userId": "gu-1"}]})
    assert res.status_code == 200
    assert queued_when_processed == [1]
    # Deleted once it succeeded; the purge queued its delayed second pass.
    assert [j["kind"] for j in db.tables["garmin_webhook_jobs"]] == ["purge_followup"]
    assert db.tables["oauth_tokens"] == []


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


def test_permission_change_with_nothing_left_purges_but_keeps_the_registration():
    """Garmin: with sharing toggled off the token stays valid and sharing can come back,
    so everything is purged but the registration and tokens are kept."""
    db = FakeDB(oauth_tokens=[_official_row()], **_garmin_data())
    app.dependency_overrides[get_admin_db] = lambda: db
    body = {"userPermissionsChange": [{"userId": "gu-1", "permissions": []}]}
    with patch.object(garmin_official, "fetch_permissions", AsyncMock(return_value=["WORKOUT_IMPORT"])), \
         patch.object(garmin_official, "delete_registration", AsyncMock(return_value=True)) as dereg:
        res = client.post(f"/v1/sync/garmin/webhook/user-permissions/{SECRET}", json=body)
    assert res.status_code == 200
    dereg.assert_not_awaited()
    [row] = db.tables["oauth_tokens"]
    assert row["granted_permissions"] == ["WORKOUT_IMPORT"] and row["access_token"] == "acc-1"
    assert not any(w["source"] == "garmin" and w["athlete_id"] == "ath-1" for w in db.tables["workouts"])
    assert all(r["source"] != "garmin" for r in db.tables["sleep_periods"])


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
    # Manual activities report "unknown": never shown as "Garmin unknown".
    garmin_official.record_device_model(db, "gu-1", "Unknown")
    assert db.tables["oauth_tokens"][0]["device_model"] == "Forerunner 965"
    assert garmin_official.connection_summary({**db.tables["oauth_tokens"][0], "device_model": "unknown"})["device_model"] is None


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


def test_refresh_sweep_disconnects_only_a_really_revoked_grant(fake_redis):
    expired = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    db = FakeDB(oauth_tokens=[_official_row(expires_at=expired)], **_garmin_data())
    with _mock_garmin(lambda req: httpx.Response(400, json={"error": "invalid_grant"})):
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
    assert res.status_code == 200  # acknowledged; the queued job is the retry
    assert [j["kind"] for j in db.tables["garmin_webhook_jobs"]] == ["lifecycle"]
    assert len(db.tables["oauth_tokens"]) == 1
    assert any(w["id"] == "w-g" for w in db.tables["workouts"])


def test_deregistration_401_is_not_success_and_is_retried_after_refresh():
    db = FakeDB(oauth_tokens=[_official_row()])
    calls = []

    async def fake_delete(token):
        calls.append(token)
        if token == "acc-1":
            raise garmin_official.GarminAccessRefused("401")
        return True

    with patch.object(garmin_official, "delete_registration", fake_delete), \
         patch.object(garmin_official, "refresh_tokens",
                      AsyncMock(return_value={"access_token": "acc-2", "refresh_token": "ref-2", "expires_in": 3600})):
        assert asyncio.run(garmin_official.deregister(db, "ath-1")) is True
    assert calls == ["acc-1", "acc-2"]


def test_delete_registration_maps_status_codes():
    with _mock_garmin(lambda req: httpx.Response(404)):
        assert asyncio.run(garmin_official.delete_registration("AT")) is True
    with _mock_garmin(lambda req: httpx.Response(401)):
        with pytest.raises(garmin_official.GarminAccessRefused):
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


# ---------------------------------------------------------------------------
# Official cutover: revocation vs config errors, circuit breaker
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status,body",
    [
        (401, {"error": "invalid_client"}),
        (400, {"error": "invalid_client"}),
        (400, {"error": "invalid_request"}),
        (403, {"error": "access_denied"}),
        (400, None),  # no OAuth error code at all
    ],
)
def test_token_endpoint_client_errors_are_not_revocation(status, body, caplog):
    resp = (lambda req: httpx.Response(status, json=body)) if body else (lambda req: httpx.Response(status, text="nope"))
    with _mock_garmin(resp):
        with pytest.raises(garmin_official.GarminAuthConfigError) as exc:
            asyncio.run(garmin_official.refresh_tokens("old"))
    assert not isinstance(exc.value, garmin_official.GarminTokenRevoked)
    assert any(r.levelname == "ERROR" and "GARMIN_CONSUMER_SECRET" in r.getMessage() for r in caplog.records)


def test_refresh_sweep_with_a_rotated_client_secret_disconnects_nobody():
    expired = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    rows = [_official_row(athlete_id=f"ath-{i}", garmin_user=f"gu-{i}", expires_at=expired) for i in range(5)]
    db = FakeDB(oauth_tokens=rows, **_garmin_data())
    calls = []

    def handler(req):
        calls.append(1)
        return httpx.Response(401, json={"error": "invalid_client"})

    with _mock_garmin(handler):
        assert asyncio.run(garmin_official.refresh_expiring_tokens(db)) == 0
    assert len(calls) == 1  # the sweep stops: every other refresh would fail the same way
    assert len(db.tables["oauth_tokens"]) == 5
    assert any(w["id"] == "w-g" for w in db.tables["workouts"])


def test_refresh_sweep_circuit_breaker_stops_mass_purge(caplog):
    expired = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    n = garmin_official.MAX_REVOKED_PER_SWEEP + 1
    rows = [_official_row(athlete_id=f"ath-{i}", garmin_user=f"gu-{i}", expires_at=expired) for i in range(n)]
    db = FakeDB(oauth_tokens=rows, **_garmin_data("ath-0"))
    with _mock_garmin(lambda req: httpx.Response(400, json={"error": "invalid_grant"})):
        asyncio.run(garmin_official.refresh_expiring_tokens(db))
    assert len(db.tables["oauth_tokens"]) == n
    assert any(w["id"] == "w-g" for w in db.tables["workouts"])
    assert any(r.levelname == "CRITICAL" for r in caplog.records)
    assert all(r.get("revoked_seen_at") for r in db.tables["oauth_tokens"])


def _rejected_rows(n, *, seen=None, start=0):
    expired = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    return [
        {**_official_row(athlete_id=f"ath-{i}", garmin_user=f"gu-{i}", expires_at=expired), "revoked_seen_at": seen}
        for i in range(start, start + n)
    ]


def _confirmed_seen():
    return (datetime.now(timezone.utc) - garmin_official.REVOKED_CONFIRM_AFTER - timedelta(minutes=1)).isoformat()


def test_refresh_sweep_breaker_still_trips_once_held_back_rows_are_confirmed(caplog, fake_redis):
    # A mass failure the breaker held back becomes "confirmed" a day later; it must not
    # turn into a mass disconnect then.
    n = garmin_official.MAX_REVOKED_PER_SWEEP + 1
    db = FakeDB(oauth_tokens=_rejected_rows(n), **_garmin_data("ath-0"))
    with _mock_garmin(lambda req: httpx.Response(400, json={"error": "invalid_grant"})):
        asyncio.run(garmin_official.refresh_expiring_tokens(db))
        assert len(db.tables["oauth_tokens"]) == n
        for row in db.tables["oauth_tokens"]:  # a day later, still rejected
            row["revoked_seen_at"] = _confirmed_seen()
        caplog.clear()
        asyncio.run(garmin_official.refresh_expiring_tokens(db))
    assert len(db.tables["oauth_tokens"]) == n
    assert any(w["id"] == "w-g" for w in db.tables["workouts"])
    assert any(r.levelname == "CRITICAL" for r in caplog.records)


def test_refresh_sweep_breaker_counts_new_and_confirmed_together(caplog, fake_redis):
    cap = garmin_official.MAX_REVOKED_PER_SWEEP
    rows = _rejected_rows(cap, seen=_confirmed_seen()) + _rejected_rows(1, start=cap)
    db = FakeDB(oauth_tokens=rows)
    with _mock_garmin(lambda req: httpx.Response(400, json={"error": "invalid_grant"})):
        asyncio.run(garmin_official.refresh_expiring_tokens(db))
    assert len(db.tables["oauth_tokens"]) == cap + 1
    assert any(r.levelname == "CRITICAL" for r in caplog.records)


def test_refresh_sweep_breaker_counts_waiting_rejections(caplog, fake_redis):
    cap = garmin_official.MAX_REVOKED_PER_SWEEP
    recent = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    rows = _rejected_rows(cap, seen=recent) + _rejected_rows(1, start=cap)
    db = FakeDB(oauth_tokens=rows)
    with _mock_garmin(lambda req: httpx.Response(400, json={"error": "invalid_grant"})):
        asyncio.run(garmin_official.refresh_expiring_tokens(db))
    assert len(db.tables["oauth_tokens"]) == cap + 1
    assert any(r.levelname == "CRITICAL" for r in caplog.records)


def test_refresh_sweep_disconnects_confirmed_rows_under_the_limit(caplog, fake_redis):
    n = garmin_official.MAX_REVOKED_PER_SWEEP
    db = FakeDB(oauth_tokens=_rejected_rows(n, seen=_confirmed_seen()))
    with _mock_garmin(lambda req: httpx.Response(400, json={"error": "invalid_grant"})):
        asyncio.run(garmin_official.refresh_expiring_tokens(db))
    assert db.tables["oauth_tokens"] == []
    assert not any(r.levelname == "CRITICAL" for r in caplog.records)


def test_refresh_sweep_waits_on_recently_seen_rejection():
    now = datetime.now(timezone.utc)
    expired = (now - timedelta(minutes=5)).isoformat()
    row = {**_official_row(expires_at=expired), "revoked_seen_at": (now - timedelta(hours=1)).isoformat()}
    db = FakeDB(oauth_tokens=[row])
    with _mock_garmin(lambda req: httpx.Response(400, json={"error": "invalid_grant"})):
        asyncio.run(garmin_official.refresh_expiring_tokens(db))
    assert len(db.tables["oauth_tokens"]) == 1


def test_refresh_sweep_under_the_breaker_limit_disconnects_revoked_grants(fake_redis):
    expired = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    n = garmin_official.MAX_REVOKED_PER_SWEEP
    rows = [_official_row(athlete_id=f"ath-{i}", garmin_user=f"gu-{i}", expires_at=expired) for i in range(n)]
    db = FakeDB(oauth_tokens=rows)
    with _mock_garmin(lambda req: httpx.Response(400, json={"error": "invalid_grant"})):
        asyncio.run(garmin_official.refresh_expiring_tokens(db))
    assert db.tables["oauth_tokens"] == []


def test_deregister_with_a_client_config_error_is_not_success():
    expired = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    db = FakeDB(oauth_tokens=[_official_row(expires_at=expired)])
    with _mock_garmin(lambda req: httpx.Response(401, json={"error": "invalid_client"})):
        assert asyncio.run(garmin_official.deregister(db, "ath-1")) is False
    with _mock_garmin(lambda req: httpx.Response(400, json={"error": "invalid_grant"})):
        assert asyncio.run(garmin_official.deregister(db, "ath-1")) is True


def test_permission_change_with_refused_access_token_uses_notification_not_disconnect():
    db = FakeDB(oauth_tokens=[_official_row()], **_garmin_data())
    body = {"userPermissionsChange": [{"userId": "gu-1", "permissions": ["ACTIVITY_EXPORT", "HEALTH_EXPORT"]}]}
    with patch.object(garmin_official, "fetch_permissions",
                      AsyncMock(side_effect=garmin_official.GarminAccessRefused("403"))):
        asyncio.run(garmin_official.handle_lifecycle_payload(db, body))
    assert len(db.tables["oauth_tokens"]) == 1
    assert any(w["id"] == "w-g" for w in db.tables["workouts"])


def test_permission_change_with_rejected_refresh_uses_notification_not_disconnect():
    # A single invalid_grant doesn't disconnect/purge here (that would bypass the sweep's
    # circuit breaker): the notification's list is used instead.
    expired = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    db = FakeDB(oauth_tokens=[_official_row(expires_at=expired)], **_garmin_data())
    body = {"userPermissionsChange": [{"userId": "gu-1", "permissions": ["ACTIVITY_EXPORT", "HEALTH_EXPORT"]}]}
    with _mock_garmin(lambda req: httpx.Response(400, json={"error": "invalid_grant"})):
        out = asyncio.run(garmin_official.handle_lifecycle_payload(db, body))
    assert out["userPermissionsChange"] == 1
    [row] = db.tables["oauth_tokens"]
    assert row["granted_permissions"] == ["ACTIVITY_EXPORT", "HEALTH_EXPORT"]
    assert any(w["id"] == "w-g" for w in db.tables["workouts"])


def test_permission_change_with_rejected_refresh_and_no_list_is_retried():
    expired = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    db = FakeDB(oauth_tokens=[_official_row(expires_at=expired)], **_garmin_data())
    with _mock_garmin(lambda req: httpx.Response(400, json={"error": "invalid_grant"})):
        with pytest.raises(garmin_official.GarminOfficialError):
            asyncio.run(garmin_official.handle_permission_changes(db, [{"userId": "gu-1"}]))
    assert len(db.tables["oauth_tokens"]) == 1
    assert any(w["id"] == "w-g" for w in db.tables["workouts"])


# ---------------------------------------------------------------------------
# Official cutover: purge keeps credential-era history
# ---------------------------------------------------------------------------

_CONNECTED_AT = "2026-12-20T00:00:00+00:00"
_BEFORE = "2026-06-01T00:00:00+00:00"
_AFTER = "2026-12-25T00:00:00+00:00"


def _mixed_history(athlete_id="ath-1") -> dict[str, list[dict]]:
    return {
        "workouts": [
            # password-login era, never touched by the API: kept
            {"id": "w-old", "athlete_id": athlete_id, "source": "garmin", "created_at": _BEFORE,
             "source_ids": {"garmin": "1"}, "garmin_activity_id": 1},
            # old row the API re-sent (marked): deleted
            {"id": "w-marked", "athlete_id": athlete_id, "source": "garmin", "created_at": _BEFORE,
             "via_garmin_api": True, "garmin_activity_id": 2},
            # created after the official connection: deleted
            {"id": "w-new", "athlete_id": athlete_id, "source": "garmin", "created_at": _AFTER, "garmin_activity_id": 3},
            # a Strava workout Garmin's API merged into: Garmin's part stripped, row kept
            {"id": "w-merged", "athlete_id": athlete_id, "source": "strava", "created_at": _AFTER,
             "primary_source": "garmin", "source_ids": {"strava": "s9", "garmin": "4"}, "garmin_activity_id": 4,
             "strava_activity_id": 9, "avg_hr": 150, "tss": 80, "device_name": "Edge 540"},
        ],
        "biometrics": [
            {"id": "b-old", "athlete_id": athlete_id, "date": "2026-06-01", "resting_hr": 48,
             "metric_sources": {"resting_hr": "garmin"}},
            {"id": "b-new", "athlete_id": athlete_id, "date": "2026-12-26", "resting_hr": 49,
             "metric_sources": {"resting_hr": "garmin"}},
            {"id": "b-marked", "athlete_id": athlete_id, "date": "2026-06-02", "resting_hr": 47, "hrv_rmssd": 60,
             "metric_sources": {"resting_hr": "garmin", "hrv_rmssd": "whoop"}, "via_garmin_api": True},
        ],
        "sleep_periods": [
            {"id": "s-old", "athlete_id": athlete_id, "source": "garmin", "created_at": _BEFORE},
            {"id": "s-marked", "athlete_id": athlete_id, "source": "garmin", "created_at": _BEFORE, "via_garmin_api": True},
            {"id": "s-new", "athlete_id": athlete_id, "source": "garmin", "created_at": _AFTER},
        ],
        "sleep_stage_segments": [],
        "heart_rate_series": [{"id": "h-old", "athlete_id": athlete_id, "source": "garmin", "created_at": _BEFORE}],
        "weigh_ins": [{"id": "wi-new", "athlete_id": athlete_id, "source": "garmin", "created_at": _AFTER}],
    }


def test_official_disconnect_keeps_password_login_history():
    db = FakeDB(oauth_tokens=[_official_row(consented_at=_CONNECTED_AT)], **_mixed_history())
    _as("ath-1", db)
    with patch.object(garmin_official, "delete_registration", AsyncMock(return_value=True)):
        res = client.delete("/v1/sync/garmin")
    assert res.status_code == 200, res.text
    assert res.json()["kept_history"] is True and res.json()["purged"] is True
    workouts = {w["id"]: w for w in db.tables["workouts"]}
    assert set(workouts) == {"w-old", "w-merged"}
    merged = workouts["w-merged"]
    assert merged["garmin_activity_id"] is None and merged["device_name"] is None
    assert "garmin" not in merged["source_ids"] and merged["source"] == "strava"
    assert merged["avg_hr"] is None and merged["tss"] is None  # Garmin was primary
    bio = {b["id"]: b for b in db.tables["biometrics"]}
    assert bio["b-old"]["resting_hr"] == 48
    # Daily biometrics go by the marker only: an unmarked row is credential-era even when
    # its day is after the connect (the row is updated in place; its date proves nothing).
    assert bio["b-new"]["resting_hr"] == 49
    assert bio["b-marked"]["resting_hr"] is None and bio["b-marked"]["hrv_rmssd"] == 60
    assert [r["id"] for r in db.tables["sleep_periods"]] == ["s-old"]
    assert [r["id"] for r in db.tables["heart_rate_series"]] == ["h-old"]
    assert db.tables["weigh_ins"] == []


def test_official_disconnect_strips_an_older_merged_workout_the_api_marked():
    # A WHOOP workout from before the official connection that Garmin's API later merged
    # into: the ingest marks it (any source), so the purge strips Garmin's part.
    data = _mixed_history()
    data["workouts"].append(
        {"id": "w-old-merged", "athlete_id": "ath-1", "source": "whoop", "created_at": _BEFORE,
         "via_garmin_api": True, "primary_source": "garmin", "source_ids": {"whoop": "x", "garmin": "5"},
         "garmin_activity_id": 5, "avg_hr": 140}
    )
    db = FakeDB(oauth_tokens=[_official_row(consented_at=_CONNECTED_AT)], **data)
    _as("ath-1", db)
    with patch.object(garmin_official, "delete_registration", AsyncMock(return_value=True)):
        assert client.delete("/v1/sync/garmin").status_code == 200
    row = next(w for w in db.tables["workouts"] if w["id"] == "w-old-merged")
    assert row["garmin_activity_id"] is None and "garmin" not in row["source_ids"]
    assert row["source"] == "whoop"


def test_biometrics_purge_pages_past_one_response(monkeypatch):
    monkeypatch.setattr(garmin_official, "_BIO_PAGE", 2)
    rows = [
        {"id": f"b{i:02d}", "athlete_id": "ath-1", "date": f"2026-01-{i + 1:02d}", "resting_hr": 50,
         "hrv_rmssd": 60, "metric_sources": {"resting_hr": "garmin", "hrv_rmssd": "whoop"}, "via_garmin_api": True}
        for i in range(5)
    ]
    db = FakeDB(biometrics=rows)
    garmin_official.purge_garmin_data(db, "ath-1", activities=False, since=_CONNECTED_AT)
    assert all(b["resting_hr"] is None and b["hrv_rmssd"] == 60 for b in db.tables["biometrics"])


def test_official_disconnect_without_history_reports_nothing_kept():
    data = _mixed_history()
    for t in data:
        data[t] = [r for r in data[t] if "old" not in r["id"]]
    db = FakeDB(oauth_tokens=[_official_row(consented_at=_CONNECTED_AT)], **data)
    _as("ath-1", db)
    with patch.object(garmin_official, "delete_registration", AsyncMock(return_value=True)):
        res = client.delete("/v1/sync/garmin")
    assert res.json()["kept_history"] is False


def test_permission_narrowing_keeps_password_login_history():
    db = FakeDB(oauth_tokens=[_official_row(consented_at=_CONNECTED_AT)], **_mixed_history())
    body = {"userPermissionsChange": [{"userId": "gu-1", "permissions": ["HEALTH_EXPORT"]}]}
    with patch.object(garmin_official, "fetch_permissions", AsyncMock(return_value=["HEALTH_EXPORT"])):
        asyncio.run(garmin_official.handle_lifecycle_payload(db, body))
    assert {w["id"] for w in db.tables["workouts"]} == {"w-old", "w-merged"}
    assert len(db.tables["sleep_periods"]) == 3  # health still shared


# ---------------------------------------------------------------------------
# Official cutover: credential rows, reconnect prompt, last push
# ---------------------------------------------------------------------------


def test_connection_reports_needs_reconnect_for_dead_credential_session(monkeypatch):
    db = FakeDB(oauth_tokens=[_official_row(auth_method="credential", refresh_token=None, last_synced_on="2026-12-30")])
    _as("ath-1", db)
    body = client.get("/v1/sync/garmin/connection").json()
    assert body["connected"] is True and body["needs_reconnect"] is True
    monkeypatch.setattr(garmin_official.settings, "GARMIN_CREDENTIAL_LOGIN_ENABLED", True)
    assert client.get("/v1/sync/garmin/connection").json()["needs_reconnect"] is False
    assert garmin_official.last_sync_at(db.tables["oauth_tokens"][0]) == "2026-12-30"


def test_mark_push_received_stamps_only_the_official_row():
    db = FakeDB(oauth_tokens=[_official_row(), _official_row(athlete_id="ath-2", garmin_user="x", auth_method="credential")])
    garmin_official.mark_push_received(db, "ath-1")
    garmin_official.mark_push_received(db, "ath-2")
    a, b = db.tables["oauth_tokens"]
    assert a["last_push_at"] and "last_push_at" not in b
    summary = garmin_official.connection_summary(a)
    assert summary["last_push_at"] == a["last_push_at"] and summary["needs_reconnect"] is False
    assert garmin_official.last_sync_at(a) == a["last_push_at"]
    db.fail_tables["oauth_tokens"] = "down"
    garmin_official.mark_push_received(db, "ath-1")  # never raises


def test_official_connect_replaces_a_credential_row():
    db = FakeDB(oauth_tokens=[{
        "athlete_id": "ath-1", "provider": "garmin", "auth_method": "credential", "external_user_id": "display",
        "access_token": "session-blob", "refresh_token": None, "last_synced_on": "2026-12-01",
        "refresh_lock_expires_at": "2999-01-01T00:00:00+00:00",
    }])
    code = asyncio.run(oauth_state.stash_pending_link("ath-1", "garmin", {"garmin_user_id": "gu-5", "access_token": "AT"}))
    _as("ath-1", db)
    assert client.post("/v1/sync/oauth/garmin/complete", json={"result": code}).status_code == 200
    [row] = db.tables["oauth_tokens"]
    assert row["auth_method"] == "oauth2" and row["external_user_id"] == "gu-5" and row["access_token"] == "AT"
    assert row["last_synced_on"] is None and row["refresh_lock_expires_at"].startswith("1970")
    assert client.get("/v1/sync/garmin/connection").json()["needs_reconnect"] is False


@pytest.mark.real_consents
def test_complete_needs_health_data_consent(monkeypatch):
    from app.services import consents as consent_service
    from tests.conftest import consented_adult_state

    state = consented_adult_state()
    state.active.pop("health_data")
    monkeypatch.setattr(consent_service, "load_consent_state", lambda db, athlete_id: state)
    db = FakeDB(oauth_tokens=[])
    code = asyncio.run(oauth_state.stash_pending_link("ath-1", "garmin", {"garmin_user_id": "gu", "access_token": "AT"}))
    _as("ath-1", db)
    res = client.post("/v1/sync/oauth/garmin/complete", json={"result": code})
    assert res.status_code == 403 and res.json()["detail"]["code"] == "consent_required"
    assert db.tables["oauth_tokens"] == []


def test_poll_session_save_never_touches_an_official_row():
    from app.services import garmin as garmin_service

    before = _official_row()
    db = FakeDB(oauth_tokens=[before])
    with patch.object(garmin_service, "serialize_session", return_value="session-blob"):
        garmin_service.persist_session(db, "ath-1", object(), "display")
        garmin_service.persist_session(db, "ath-9", object(), "display")  # no row: nothing created
    assert db.tables["oauth_tokens"] == [before]


def test_credential_connect_creates_refreshes_and_refuses_official_rows():
    from app.services import garmin as garmin_service

    db = FakeDB(oauth_tokens=[])
    with patch.object(garmin_service, "serialize_session", return_value="blob-1"):
        garmin_service.connect_credential_session(db, "ath-1", object(), "display")
    [row] = db.tables["oauth_tokens"]
    assert row["auth_method"] == "credential" and row["external_user_id"] == "display"
    with patch.object(garmin_service, "serialize_session", return_value="blob-2"):
        garmin_service.connect_credential_session(db, "ath-1", object(), "display")
    assert [r["access_token"] for r in db.tables["oauth_tokens"]] == ["blob-2"]
    before = _official_row()
    official = FakeDB(oauth_tokens=[before])
    with patch.object(garmin_service, "serialize_session", return_value="blob"):
        with pytest.raises(garmin_service.GarminOfficialConnected):
            garmin_service.connect_credential_session(official, "ath-1", object(), "display")
    assert official.tables["oauth_tokens"] == [before]


def test_password_connect_is_409_when_officially_connected(monkeypatch):
    monkeypatch.setattr(garmin_sync.settings, "GARMIN_CREDENTIAL_LOGIN_ENABLED", True)
    before = _official_row()
    db = FakeDB(oauth_tokens=[before])
    _as("ath-1", db)
    fake = SimpleNamespace(display_name="display")
    with patch.object(garmin_sync.garmin_service, "login", return_value=fake), \
         patch.object(garmin_sync.garmin_service, "serialize_session", return_value="blob"), \
         patch.object(garmin_sync, "_schedule_backfill") as sched:
        res = client.post("/v1/sync/garmin/connect", json={"username": "u", "password": "p"})
    assert res.status_code == 409
    sched.assert_not_called()
    assert db.tables["oauth_tokens"] == [before]


# ---------------------------------------------------------------------------
# Official cutover: account deletion / consent withdrawal queue a Garmin retry
# ---------------------------------------------------------------------------


def test_account_deletion_queues_garmin_retry_when_garmin_is_down():
    db = FakeDB(oauth_tokens=[_official_row(id="tok-1")])
    with patch.object(garmin_official, "delete_registration", AsyncMock(return_value=False)), \
         patch.object(account_deletion.httpx, "AsyncClient") as http:
        http.return_value.__aenter__.return_value = AsyncMock()
        out = asyncio.run(account_deletion.deregister_providers(db, "ath-1"))
    assert out["garmin"] is False
    [job] = db.tables["account_cleanup_jobs"]
    assert job["kind"] == "provider_revoke" and job["payload"]["provider"] == "garmin"
    assert job["payload"]["external_user_id"] == "gu-1" and job["payload"]["token_row_id"] == "tok-1"


def test_account_deletion_queues_nothing_for_a_credential_session():
    db = FakeDB(oauth_tokens=[_official_row(auth_method="credential")])
    with patch.object(account_deletion.httpx, "AsyncClient") as http:
        http.return_value.__aenter__.return_value = AsyncMock()
        out = asyncio.run(account_deletion.deregister_providers(db, "ath-1"))
    assert "garmin" not in out
    assert db.tables.get("account_cleanup_jobs", []) == []


def test_consent_withdrawal_queues_garmin_retry_and_drops_tokens():
    from app.services import consents

    db = FakeDB(oauth_tokens=[_official_row(id="tok-1")], athletes=[{"id": "ath-1"}])
    with patch.object(garmin_official, "delete_registration", AsyncMock(return_value=False)), \
         patch.object(account_deletion.httpx, "AsyncClient") as http:
        http.return_value.__aenter__.return_value = AsyncMock()
        asyncio.run(consents.disconnect_providers(db, "ath-1"))
    assert db.tables["oauth_tokens"] == []
    assert [j["payload"]["provider"] for j in db.tables["account_cleanup_jobs"]] == ["garmin"]


def _queued_garmin_revoke(db):
    with patch.object(garmin_official, "delete_registration", AsyncMock(return_value=False)), \
         patch.object(account_deletion.httpx, "AsyncClient") as http:
        http.return_value.__aenter__.return_value = AsyncMock()
        asyncio.run(account_deletion.deregister_providers(db, "ath-1"))
    [job] = db.tables["account_cleanup_jobs"]
    return job["payload"]


def test_queued_garmin_revoke_records_the_connection_generation():
    db = FakeDB(oauth_tokens=[_official_row(id="tok-1", connection_id="gen-1", consented_at=_CONNECTED_AT)])
    payload = _queued_garmin_revoke(db)
    assert payload["connection_id"] == "gen-1" and payload["consented_at"] == _CONNECTED_AT


def test_queued_garmin_revoke_leaves_a_reconnected_registration_alone():
    # Consent withdrawn (purge failed, row kept), consent re-granted, Garmin reconnected:
    # same token row id, new generation. The old retry must not DELETE the new registration.
    from app.services import cleanup_queue

    db = FakeDB(oauth_tokens=[_official_row(id="tok-1", connection_id="gen-1", consented_at=_CONNECTED_AT)])
    payload = _queued_garmin_revoke(db)
    db.tables["oauth_tokens"][0].update(
        connection_id="gen-2", consented_at=_AFTER, access_token="acc-new", refresh_token="ref-new"
    )
    with patch.object(garmin_official, "delete_registration", AsyncMock(return_value=True)) as dereg:
        assert asyncio.run(cleanup_queue._run_provider_revoke(db, payload)) is True  # done, dropped
    dereg.assert_not_awaited()


@pytest.mark.parametrize("still_there", [False, True])
def test_queued_garmin_revoke_runs_for_the_same_or_a_deleted_connection(still_there):
    from app.services import cleanup_queue

    db = FakeDB(oauth_tokens=[_official_row(id="tok-1", connection_id="gen-1", consented_at=_CONNECTED_AT)])
    payload = _queued_garmin_revoke(db)
    if still_there:  # the same connection, tokens blanked after a failed purge
        db.tables["oauth_tokens"][0].update(access_token="", refresh_token=None)
    else:  # the account (and its token row) was deleted
        db.tables["oauth_tokens"] = []
    with patch.object(garmin_official, "delete_registration", AsyncMock(return_value=True)) as dereg:
        assert asyncio.run(cleanup_queue._run_provider_revoke(db, payload)) is True
    dereg.assert_awaited_once()


def test_garmin_revoke_retry_outcomes():
    # Garmin confirms with the stored access token.
    with patch.object(garmin_official, "delete_registration", AsyncMock(return_value=True)):
        assert asyncio.run(account_deletion.revoke_garmin_registration("AT", "RT")) is True
    # Stale access token -> refresh -> DELETE.
    with patch.object(garmin_official, "delete_registration",
                      AsyncMock(side_effect=[garmin_official.GarminAccessRefused("401"), True])), \
         patch.object(garmin_official, "refresh_tokens", AsyncMock(return_value={"access_token": "AT2"})):
        assert asyncio.run(account_deletion.revoke_garmin_registration("AT", "RT")) is True
    # Refresh says invalid_grant: the grant is already gone.
    with patch.object(garmin_official, "delete_registration", AsyncMock(side_effect=garmin_official.GarminAccessRefused("401"))), \
         patch.object(garmin_official, "refresh_tokens", AsyncMock(side_effect=garmin_official.GarminTokenRevoked("x"))):
        assert asyncio.run(account_deletion.revoke_garmin_registration("AT", "RT")) is True
    # Config error or Garmin down: try again later.
    with patch.object(garmin_official, "delete_registration", AsyncMock(side_effect=garmin_official.GarminAccessRefused("401"))), \
         patch.object(garmin_official, "refresh_tokens", AsyncMock(side_effect=garmin_official.GarminAuthConfigError("x"))):
        assert asyncio.run(account_deletion.revoke_garmin_registration("AT", "RT")) is False
    with patch.object(garmin_official, "delete_registration", AsyncMock(return_value=False)):
        assert asyncio.run(account_deletion.revoke_garmin_registration("AT", "RT")) is False


def test_queued_deregistration_skips_a_connection_linked_after_it_arrived():
    # The user reconnected (same Garmin user id) after the notification was queued.
    now = datetime.now(timezone.utc)
    row = {**_official_row(), "consented_at": now.isoformat()}
    db = FakeDB(oauth_tokens=[row], **_garmin_data())
    received = (now - timedelta(hours=1)).isoformat()
    n = asyncio.run(garmin_official.handle_deregistrations(db, [{"userId": "gu-1"}], received_at=received))
    assert n == 0
    assert len(db.tables["oauth_tokens"]) == 1
    # Without a newer link it still disconnects.
    n = asyncio.run(garmin_official.handle_deregistrations(db, [{"userId": "gu-1"}], received_at=now + timedelta(minutes=1)))
    assert n == 1 and db.tables["oauth_tokens"] == []


def test_queued_permission_change_skips_a_newer_connection():
    now = datetime.now(timezone.utc)
    row = {**_official_row(), "consented_at": now.isoformat()}
    db = FakeDB(oauth_tokens=[row], **_garmin_data())
    body = [{"userId": "gu-1", "permissions": []}]
    n = asyncio.run(garmin_official.handle_permission_changes(db, body, received_at=(now - timedelta(hours=1)).isoformat()))
    assert n == 0
    assert any(w["id"] == "w-g" for w in db.tables["workouts"])


def test_lifecycle_job_records_when_it_arrived_and_waits_a_full_lease():
    from app.services import garmin_official_jobs

    db = FakeDB(garmin_webhook_jobs=[])
    queued = garmin_official_jobs.enqueue_lifecycle(db, "deregistrations", [{"userId": "gu-1", "accessToken": "x"}])
    job = db.tables["garmin_webhook_jobs"][0]
    assert job["id"] == queued["id"]
    assert job["payload"]["received_at"]
    assert "accessToken" not in job["payload"]["entries"][0]
    wait = datetime.fromisoformat(job["next_attempt_at"]) - datetime.now(timezone.utc)
    assert wait > timedelta(seconds=garmin_official_jobs.WEBHOOK_LEASE_S - 30)


# ---------------------------------------------------------------------------
# Round 2: connection generation (compare-and-act), shared sweep breaker, provenance
# ---------------------------------------------------------------------------


def test_link_row_sets_a_new_connection_generation_every_time():
    a = garmin_official.link_row("ath-1", {"garmin_user_id": "gu", "access_token": "AT"})
    b = garmin_official.link_row("ath-1", {"garmin_user_id": "gu", "access_token": "AT"})
    assert a["connection_id"] and b["connection_id"] and a["connection_id"] != b["connection_id"]


def test_load_connection_by_garmin_user_returns_generation_and_permissions():
    db = FakeDB(oauth_tokens=[_official_row(connection_id="gen-1")])
    row = garmin_official.load_connection_by_garmin_user(db, "gu-1")
    assert row["connection_id"] == "gen-1"
    assert row["granted_permissions"] == ["ACTIVITY_EXPORT", "HEALTH_EXPORT"]


def test_still_connected():
    db = FakeDB(oauth_tokens=[_official_row(connection_id="gen-1", granted_permissions=["ACTIVITY_EXPORT"])])
    ok = garmin_official.still_connected
    assert ok(db, "ath-1", "gen-1") is True
    assert ok(db, "ath-1", "gen-1", garmin_official.PERMISSION_ACTIVITY) is True
    assert ok(db, "ath-1", "gen-1", garmin_official.PERMISSION_HEALTH) is False  # withdrawn
    assert ok(db, "ath-1", "gen-0") is False  # reconnected since
    assert ok(db, "ath-1", None) is False
    assert ok(db, "ath-2", "gen-1") is False
    db.tables["oauth_tokens"][0]["granted_permissions"] = None  # unknown = allowed
    assert ok(db, "ath-1", "gen-1", garmin_official.PERMISSION_HEALTH) is True
    db.tables["oauth_tokens"][0].update(access_token="", refresh_token=None)  # being disconnected
    assert ok(db, "ath-1", "gen-1") is False
    legacy = FakeDB(oauth_tokens=[_official_row()])  # written before connection_id existed
    assert ok(legacy, "ath-1", None) is True and ok(legacy, "ath-1", "gen-1") is False
    credential = FakeDB(oauth_tokens=[_official_row(auth_method="credential", connection_id="gen-1")])
    assert ok(credential, "ath-1", "gen-1") is False
    db.fail_tables["oauth_tokens"] = "down"
    assert ok(db, "ath-1", "gen-1") is False


def test_overlapping_deregistrations_do_not_purge_credential_history():
    """Blocker 1: the second handler read the row before the first deleted it. Its
    disconnect must not find 'no row', fall back to since=None and purge everything."""
    db = FakeDB(oauth_tokens=[_official_row(consented_at=_CONNECTED_AT, connection_id="gen-1")], **_mixed_history())
    stale = garmin_official.load_connection_by_garmin_user(db, "gu-1")
    assert asyncio.run(garmin_official.handle_deregistrations(db, [{"userId": "gu-1"}])) == 1
    after_first = {t: [dict(r) for r in rows] for t, rows in db.tables.items()}
    assert {w["id"] for w in db.tables["workouts"]} == {"w-old", "w-merged"}

    with patch.object(garmin_official, "load_connection_by_garmin_user", lambda *_a: stale):
        assert asyncio.run(garmin_official.handle_deregistrations(db, [{"userId": "gu-1"}])) == 0
    assert db.tables == after_first  # nothing more purged: w-old, b-old, s-old, h-old kept


def test_disconnect_with_a_changed_generation_touches_nothing():
    db = FakeDB(oauth_tokens=[_official_row(connection_id="gen-new")], **_garmin_data())
    out = asyncio.run(garmin_official.disconnect(db, "ath-1", call_garmin=False, connection_id="gen-old"))
    assert out["skipped"] == "connection_changed" and out["purged"] == {}
    assert db.tables["oauth_tokens"][0]["access_token"] == "acc-1"
    assert any(w["id"] == "w-g" for w in db.tables["workouts"])


def test_disconnect_without_a_row_purges_nothing():
    db = FakeDB(oauth_tokens=[], **_garmin_data())
    out = asyncio.run(garmin_official.disconnect(db, "ath-1"))
    assert out["skipped"] == "not_connected"
    assert any(w["id"] == "w-g" for w in db.tables["workouts"])


def test_reconnect_during_purge_survives_the_final_delete():
    """Blocker 5 (disconnect half): the user reconnected while the old connection's purge
    ran; the final delete must not remove the new connection."""
    db = FakeDB(oauth_tokens=[_official_row(connection_id="gen-1")], **_garmin_data())
    real_purge = garmin_official.purge_garmin_data

    def purge_then_reconnect(db_, athlete_id, **kw):
        out = real_purge(db_, athlete_id, **kw)
        db_.tables["oauth_tokens"][:] = [_official_row(access_token="acc-new", refresh_token="ref-new", connection_id="gen-2")]
        return out

    with patch.object(garmin_official, "purge_garmin_data", purge_then_reconnect):
        asyncio.run(garmin_official.disconnect(db, "ath-1", call_garmin=False))
    [row] = db.tables["oauth_tokens"]
    assert row["connection_id"] == "gen-2" and row["access_token"] == "acc-new"


def test_reconnect_during_in_flight_refresh_is_not_overwritten():
    """Blocker 5: the old connection's refresh response arrives after a reconnect."""
    expired = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    db = FakeDB(oauth_tokens=[_official_row(expires_at=expired, connection_id="gen-1")])
    new_row = _official_row(access_token="acc-new", refresh_token="ref-new", connection_id="gen-2")

    async def slow_refresh(refresh_token):
        assert refresh_token == "ref-1"
        db.tables["oauth_tokens"][:] = [dict(new_row)]  # /complete upserted the new connection
        return {"access_token": "acc-old-2", "refresh_token": "ref-old-2", "expires_in": 3600}

    with patch.object(garmin_official, "refresh_tokens", slow_refresh):
        fields = asyncio.run(garmin_official._claim_and_refresh(db, "ath-1", "ref-1"))
    assert fields is None
    [row] = db.tables["oauth_tokens"]
    assert row["access_token"] == "acc-new" and row["refresh_token"] == "ref-new" and row["connection_id"] == "gen-2"


def test_refresh_after_tokens_were_blanked_does_not_revive_them():
    expired = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    db = FakeDB(oauth_tokens=[_official_row(expires_at=expired, connection_id="gen-1")])

    async def slow_refresh(_rt):
        db.tables["oauth_tokens"][0].update(access_token="", refresh_token=None)  # disconnect blanked them
        return {"access_token": "acc-2", "refresh_token": "ref-2", "expires_in": 3600}

    with patch.object(garmin_official, "refresh_tokens", slow_refresh):
        assert asyncio.run(garmin_official._claim_and_refresh(db, "ath-1", "ref-1")) is None
    assert db.tables["oauth_tokens"][0]["refresh_token"] is None


def _revoked_rows(n):
    expired = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    return [
        _official_row(athlete_id=f"ath-{i}", garmin_user=f"gu-{i}", expires_at=expired, connection_id=f"gen-{i}")
        for i in range(n)
    ]


def test_refresh_breaker_counts_rejections_across_replicas(fake_redis, caplog):
    """Blocker 4: four simultaneous invalid_grant answers, two replicas sweeping at once
    against shared Redis. Split 2 + 2 per replica, neither would reach the limit of 3;
    the shared sweep lease makes one sweep see all four and trip the breaker."""
    assert garmin_official.MAX_REVOKED_PER_SWEEP == 3
    db = FakeDB(oauth_tokens=_revoked_rows(4), **_garmin_data("ath-0"))

    async def two_replicas():
        return await asyncio.gather(
            garmin_official.refresh_expiring_tokens(db), garmin_official.refresh_expiring_tokens(db)
        )

    with _mock_garmin(lambda req: httpx.Response(400, json={"error": "invalid_grant"})):
        asyncio.run(two_replicas())
    assert len(db.tables["oauth_tokens"]) == 4
    assert any(w["id"] == "w-g" for w in db.tables["workouts"])
    assert any(r.levelname == "CRITICAL" for r in caplog.records)
    assert fake_redis.kv == {}  # lease released


def test_refresh_sweep_skips_while_another_replica_holds_the_lease(fake_redis):
    fake_redis.kv[garmin_official._sweep_lease_key()] = "other-replica"
    db = FakeDB(oauth_tokens=_revoked_rows(1))
    calls = []
    with _mock_garmin(lambda req: (calls.append(1), httpx.Response(400, json={"error": "invalid_grant"}))[1]):
        assert asyncio.run(garmin_official.refresh_expiring_tokens(db)) == 0
    assert calls == [] and len(db.tables["oauth_tokens"]) == 1
    assert fake_redis.kv[garmin_official._sweep_lease_key()] == "other-replica"


@pytest.mark.parametrize("redis_state", ["none", "down"])
def test_refresh_sweep_without_shared_state_refreshes_but_disconnects_nobody(monkeypatch, redis_state):
    r = FakeRedis()
    r.fail = redis_state == "down"
    monkeypatch.setattr(garmin_official, "get_redis", lambda: None if redis_state == "none" else r)
    expired = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    rows = [*_revoked_rows(1), _official_row(athlete_id="ath-ok", garmin_user="gu-ok", expires_at=expired,
                                             refresh_token="ref-ok", connection_id="gen-ok")]
    db = FakeDB(oauth_tokens=rows, **_garmin_data("ath-0"))

    def handler(req):
        form = dict(urllib.parse.parse_qsl(req.content.decode()))
        if form["refresh_token"] == "ref-ok":
            return httpx.Response(200, json={"access_token": "acc-ok-2", "refresh_token": "ref-ok-2", "expires_in": 3600})
        return httpx.Response(400, json={"error": "invalid_grant"})

    with _mock_garmin(handler):
        assert asyncio.run(garmin_official.refresh_expiring_tokens(db)) == 1
    by_id = {r["athlete_id"]: r for r in db.tables["oauth_tokens"]}
    assert set(by_id) == {"ath-0", "ath-ok"}  # the rejected one is kept this sweep
    assert by_id["ath-0"]["revoked_seen_at"]
    assert by_id["ath-ok"]["refresh_token"] == "ref-ok-2"
    assert any(w["id"] == "w-g" for w in db.tables["workouts"])


def test_refresh_sweep_lease_lost_mid_sweep_disconnects_nobody(fake_redis):
    db = FakeDB(oauth_tokens=_revoked_rows(1))
    key = garmin_official._sweep_lease_key()

    def handler(req):
        fake_redis.kv[key] = "someone-else"  # our lease expired and another replica took it
        return httpx.Response(400, json={"error": "invalid_grant"})

    with _mock_garmin(handler):
        asyncio.run(garmin_official.refresh_expiring_tokens(db))
    assert len(db.tables["oauth_tokens"]) == 1
    assert fake_redis.kv[key] == "someone-else"  # not released: it isn't ours


def test_refresh_sweep_does_not_disconnect_a_connection_replaced_mid_sweep(fake_redis):
    db = FakeDB(oauth_tokens=_revoked_rows(1))

    def handler(req):
        # The user reconnected (new generation; same refresh token value is irrelevant).
        db.tables["oauth_tokens"][0]["connection_id"] = "gen-new"
        return httpx.Response(400, json={"error": "invalid_grant"})

    with _mock_garmin(handler):
        asyncio.run(garmin_official.refresh_expiring_tokens(db))
    [row] = db.tables["oauth_tokens"]
    assert row["connection_id"] == "gen-new" and not row.get("revoked_seen_at")


def test_same_day_credential_history_is_kept():
    """Blocker 2: a morning credential sync, then a 7 PM official connect. The morning's
    unmarked rows (biometrics for that day, sleep created that morning) are kept."""
    connected = "2026-12-20T19:00:00+00:00"
    data = {
        "biometrics": [
            {"id": "b-morning", "athlete_id": "ath-1", "date": "2026-12-20", "resting_hr": 48,
             "metric_sources": {"resting_hr": "garmin"}},
            {"id": "b-api", "athlete_id": "ath-1", "date": "2026-12-20", "resting_hr": 47,
             "metric_sources": {"resting_hr": "garmin"}, "via_garmin_api": True},
        ],
        "sleep_periods": [
            {"id": "s-morning", "athlete_id": "ath-1", "source": "garmin", "created_at": "2026-12-20T08:00:00+00:00"},
            {"id": "s-evening", "athlete_id": "ath-1", "source": "garmin", "created_at": "2026-12-20T21:00:00+00:00"},
        ],
    }
    db = FakeDB(oauth_tokens=[_official_row(consented_at=connected, connection_id="gen-1")], **data)
    asyncio.run(garmin_official.disconnect(db, "ath-1", call_garmin=False))
    assert [b["id"] for b in db.tables["biometrics"]] == ["b-morning"]
    assert [s["id"] for s in db.tables["sleep_periods"]] == ["s-morning"]


def test_garmin_api_weigh_in_marks_the_daily_biometric():
    """Blocker 2, inverse: the daily weight written from an official-API weigh-in carries
    the marker, so the disconnect purge clears it; a credential-era one doesn't."""
    from datetime import date

    from app.services import weight

    db = FakeDB(
        weigh_ins=[
            {"athlete_id": "ath-1", "date": "2026-12-21", "measured_at": "2026-12-21T07:00:00+00:00",
             "weight_kg": 70.0, "source": "garmin", "via_garmin_api": True},
            {"athlete_id": "ath-1", "date": "2026-12-10", "measured_at": "2026-12-10T07:00:00+00:00",
             "weight_kg": 71.0, "source": "garmin"},
        ],
        biometrics=[],
    )
    weight.refresh_daily_weight(db, "ath-1", date(2026, 12, 21))
    weight.refresh_daily_weight(db, "ath-1", date(2026, 12, 10))
    bio = {b["date"]: b for b in db.tables["biometrics"]}
    assert bio["2026-12-21"]["via_garmin_api"] is True and bio["2026-12-21"]["weight_kg"] == 70.0
    assert "via_garmin_api" not in bio["2026-12-10"]


def test_malformed_permissions_response_is_unknown_not_empty():
    for body in ({"unexpected": True}, [1, 2], "ACTIVITY_EXPORT", None):
        with _mock_garmin(lambda req, body=body: httpx.Response(200, json=body)):
            with pytest.raises(garmin_official.GarminOfficialError):
                asyncio.run(garmin_official.fetch_permissions("AT"))
    with _mock_garmin(lambda req: httpx.Response(200, json=[])):
        assert asyncio.run(garmin_official.fetch_permissions("AT")) == []  # a real "nothing"


def test_malformed_permissions_response_does_not_purge():
    db = FakeDB(oauth_tokens=[_official_row(connection_id="gen-1")], **_garmin_data())
    with _mock_garmin(lambda req: httpx.Response(200, json={"unexpected": "shape"})):
        with pytest.raises(garmin_official.GarminOfficialError):
            asyncio.run(garmin_official.handle_permission_changes(db, [{"userId": "gu-1"}]))
        # A malformed notification list is unknown too.
        with pytest.raises(garmin_official.GarminOfficialError):
            asyncio.run(garmin_official.handle_permission_changes(db, [{"userId": "gu-1", "permissions": [None]}]))
    assert db.tables["oauth_tokens"][0]["granted_permissions"] == ["ACTIVITY_EXPORT", "HEALTH_EXPORT"]
    assert any(w["id"] == "w-g" for w in db.tables["workouts"])
    assert len(db.tables["sleep_periods"]) == 2


def test_permission_change_for_a_replaced_connection_purges_nothing():
    db = FakeDB(oauth_tokens=[_official_row(connection_id="gen-2")], **_garmin_data())
    stale = {**garmin_official.load_connection_by_garmin_user(db, "gu-1"), "connection_id": "gen-1"}
    with patch.object(garmin_official, "load_connection_by_garmin_user", lambda *_a: stale), \
         patch.object(garmin_official, "fetch_permissions", AsyncMock(return_value=[])):
        assert asyncio.run(garmin_official.handle_permission_changes(db, [{"userId": "gu-1"}])) == 0
    assert db.tables["oauth_tokens"][0]["granted_permissions"] == ["ACTIVITY_EXPORT", "HEALTH_EXPORT"]
    assert any(w["id"] == "w-g" for w in db.tables["workouts"])


def test_consent_withdrawal_deregisters_and_purges_official_garmin():
    from app.services import consents

    db = FakeDB(
        oauth_tokens=[_official_row(connection_id="gen-1", consented_at=_CONNECTED_AT),
                      {"athlete_id": "ath-1", "provider": "whoop", "access_token": "w"}],
        athletes=[{"id": "ath-1"}],
        **_mixed_history(),
    )
    with patch.object(garmin_official, "delete_registration", AsyncMock(return_value=True)) as dereg, \
         patch.object(account_deletion.httpx, "AsyncClient") as http:
        http.return_value.__aenter__.return_value = AsyncMock()
        asyncio.run(consents.disconnect_providers(db, "ath-1"))
    dereg.assert_awaited_once_with("acc-1")
    assert db.tables["oauth_tokens"] == []
    assert {w["id"] for w in db.tables["workouts"]} == {"w-old", "w-merged"}  # API data purged
    assert [r["id"] for r in db.tables["sleep_periods"]] == ["s-old"]


def test_consent_withdrawal_keeps_blanked_garmin_row_when_the_purge_fails():
    from app.services import consents

    db = FakeDB(
        oauth_tokens=[_official_row(connection_id="gen-1"),
                      {"athlete_id": "ath-1", "provider": "whoop", "access_token": "w"}],
        athletes=[{"id": "ath-1"}],
        **_garmin_data(),
    )
    db.fail_tables["biometrics"] = "db blip"
    with patch.object(garmin_official, "delete_registration", AsyncMock(return_value=True)), \
         patch.object(account_deletion.httpx, "AsyncClient") as http:
        http.return_value.__aenter__.return_value = AsyncMock()
        asyncio.run(consents.disconnect_providers(db, "ath-1"))
    [row] = db.tables["oauth_tokens"]  # WHOOP gone, Garmin kept for the purge retry
    assert row["provider"] == "garmin" and row["access_token"] == "" and row["refresh_token"] is None
    assert garmin_official.still_connected(db, "ath-1", "gen-1") is False  # ingest stops
    # The retry (e.g. "Disconnect Garmin") finishes without calling Garmin again.
    del db.fail_tables["biometrics"]
    with patch.object(garmin_official, "delete_registration", AsyncMock()) as dereg:
        asyncio.run(garmin_official.disconnect(db, "ath-1"))
    dereg.assert_not_awaited()
    assert db.tables["oauth_tokens"] == []
    assert "b1" not in {b["id"] for b in db.tables["biometrics"]}


# ---------------------------------------------------------------------------
# Purge vs in-flight writes: scoped purge and the delayed follow-up pass
# ---------------------------------------------------------------------------


def _late_rows(athlete_id="ath-1") -> dict[str, list[dict]]:
    """Rows an in-flight ingest write left behind after the purge ran (API-marked)."""
    return {
        "workouts": [
            {"id": "w-late", "athlete_id": athlete_id, "source": "garmin", "source_ids": {"garmin": "9"},
             "garmin_activity_id": 9, "created_at": _AFTER, "via_garmin_api": True},
            {"id": "w-old", "athlete_id": athlete_id, "source": "garmin", "source_ids": {"garmin": "1"},
             "garmin_activity_id": 1, "created_at": _BEFORE},
        ],
        "biometrics": [
            {"id": "b-late", "athlete_id": athlete_id, "date": "2026-12-26", "resting_hr": 50,
             "metric_sources": {"resting_hr": "garmin"}, "via_garmin_api": True},
        ],
        "sleep_periods": [
            {"id": "s-late", "athlete_id": athlete_id, "source": "garmin", "date": "2026-12-26",
             "created_at": _AFTER, "via_garmin_api": True},
            {"id": "s-other-day", "athlete_id": athlete_id, "source": "garmin", "date": "2026-12-27",
             "created_at": _AFTER, "via_garmin_api": True},
        ],
        "sleep_stage_segments": [],
        "heart_rate_series": [],
        "weigh_ins": [],
    }


def _followup_jobs(db):
    return [j for j in db.tables.get("garmin_webhook_jobs", []) if j["kind"] == "purge_followup"]


def _run_followup(db, job):
    from app.services import garmin_official_jobs as jobs

    return asyncio.run(jobs._run_and_finish(db, {**job, "attempts": 1}))


def test_scoped_purge_touches_only_the_given_workouts_and_days():
    """The ingest's undo of a write that raced a purge: only what that write stored."""
    db = FakeDB(**_late_rows())
    garmin_official.purge_garmin_data(
        db, "ath-1", activities=True, health=False, since=_CONNECTED_AT, workout_ids=["w-late"], dates=[],
    )
    assert {w["id"] for w in db.tables["workouts"]} == {"w-old"}
    garmin_official.purge_garmin_data(
        db, "ath-1", activities=False, health=True, since=_CONNECTED_AT, workout_ids=[], dates=["2026-12-26"],
    )
    assert [r["id"] for r in db.tables["sleep_periods"]] == ["s-other-day"]
    assert db.tables["biometrics"] == []
    # An empty scope is nothing, not everything.
    assert garmin_official.purge_garmin_data(db, "ath-1", since=_CONNECTED_AT, workout_ids=[], dates=[]) == {}
    assert len(db.tables["sleep_periods"]) == 1


def test_disconnect_queues_a_delayed_followup_purge_with_what_it_needs():
    db = FakeDB(oauth_tokens=[_official_row(connection_id="gen-1", consented_at=_CONNECTED_AT)], **_garmin_data())
    asyncio.run(garmin_official.disconnect(db, "ath-1", call_garmin=False, reason="garmin_deregistration"))
    assert db.tables["oauth_tokens"] == []
    [job] = _followup_jobs(db)
    p = job["payload"]
    assert (p["athlete_id"], p["connection_id"], p["since"]) == ("ath-1", "gen-1", _CONNECTED_AT)
    assert p["activities"] is True and p["health"] is True and p["reason"] == "garmin_deregistration"
    due = (datetime.fromisoformat(job["next_attempt_at"]) - datetime.now(timezone.utc)).total_seconds()
    assert garmin_official.PURGE_FOLLOWUP_DELAY_S - 30 < due <= garmin_official.PURGE_FOLLOWUP_DELAY_S


def test_followup_purge_removes_a_write_that_landed_after_the_purge():
    """The race: an ingest write passed its connection check just before the purge and
    landed after it. The delayed pass (oauth row already gone) removes it, keeps
    password-login history, and its job is deleted once done."""
    db = FakeDB(oauth_tokens=[_official_row(connection_id="gen-1", consented_at=_CONNECTED_AT)])
    asyncio.run(garmin_official.disconnect(db, "ath-1", call_garmin=False))
    [job] = _followup_jobs(db)
    for table, rows in _late_rows().items():
        db.tables.setdefault(table, []).extend(rows)  # the in-flight write lands now
    assert _run_followup(db, job) == "done"
    assert {w["id"] for w in db.tables["workouts"]} == {"w-old"}  # credential era kept
    assert db.tables["sleep_periods"] == [] and db.tables["biometrics"] == []
    assert db.tables["garmin_webhook_jobs"] == []
    # Idempotent: a second run (lease ran out mid-way) changes nothing and succeeds.
    assert asyncio.run(garmin_official.run_purge_followup(db, job["payload"])) == {
        "purged": {"workouts": 0, "health_rows": 0}
    }


def test_followup_purge_skips_a_newer_connection():
    """Reconnected before the pass ran: the old connection's late rows can't be told apart
    from the new one's, so nothing is deleted on a guess."""
    db = FakeDB(oauth_tokens=[_official_row(connection_id="gen-1", consented_at=_CONNECTED_AT)])
    asyncio.run(garmin_official.disconnect(db, "ath-1", call_garmin=False))
    [job] = _followup_jobs(db)
    db.tables["oauth_tokens"] = [_official_row(connection_id="gen-2", consented_at=_AFTER)]
    for table, rows in _late_rows().items():
        db.tables.setdefault(table, []).extend(rows)
    assert asyncio.run(garmin_official.run_purge_followup(db, job["payload"])) == {"skipped": "reconnected"}
    assert {w["id"] for w in db.tables["workouts"]} == {"w-late", "w-old"}
    # A password login linked meanwhile is another connection too.
    db.tables["oauth_tokens"] = [_official_row(auth_method="credential", connection_id=None)]
    assert asyncio.run(garmin_official.run_purge_followup(db, job["payload"])) == {"skipped": "reconnected"}


def test_followup_purge_finishes_a_stuck_disconnect_of_the_same_connection():
    db = FakeDB(oauth_tokens=[_official_row(connection_id="gen-1", access_token="", refresh_token=None)], **_late_rows())
    payload = {"athlete_id": "ath-1", "connection_id": "gen-1", "since": _CONNECTED_AT, "activities": True, "health": True}
    out = asyncio.run(garmin_official.run_purge_followup(db, payload))
    assert out["purged"]["workouts"] == 1
    assert {w["id"] for w in db.tables["workouts"]} == {"w-old"}


def test_permission_narrowing_queues_a_followup_for_the_withdrawn_kind_only():
    db = FakeDB(oauth_tokens=[_official_row(connection_id="gen-1", consented_at=_CONNECTED_AT)])
    body = {"userPermissionsChange": [{"userId": "gu-1", "permissions": ["ACTIVITY_EXPORT"]}]}
    with patch.object(garmin_official, "fetch_permissions", AsyncMock(return_value=["ACTIVITY_EXPORT"])):
        asyncio.run(garmin_official.handle_lifecycle_payload(db, body))
    [job] = _followup_jobs(db)
    assert job["payload"]["activities"] is False and job["payload"]["health"] is True
    for table, rows in _late_rows().items():
        db.tables.setdefault(table, []).extend(rows)
    assert _run_followup(db, job) == "done"
    assert db.tables["sleep_periods"] == [] and db.tables["biometrics"] == []  # health: late rows gone
    assert {w["id"] for w in db.tables["workouts"]} == {"w-late", "w-old"}  # activities still shared


def test_followup_purge_leaves_a_kind_shared_again():
    db = FakeDB(oauth_tokens=[_official_row(connection_id="gen-1")], **_late_rows())
    payload = {"athlete_id": "ath-1", "connection_id": "gen-1", "since": _CONNECTED_AT, "activities": False, "health": True}
    assert asyncio.run(garmin_official.run_purge_followup(db, payload)) == {"skipped": "granted_again"}
    assert len(db.tables["sleep_periods"]) == 2
    # Permissions unknown (NULL = allowed): never purged on a guess.
    db.tables["oauth_tokens"][0]["granted_permissions"] = None
    assert asyncio.run(garmin_official.run_purge_followup(db, payload)) == {"skipped": "granted_again"}


def test_followup_purge_failure_is_retried():
    from app.services import garmin_official_jobs as jobs

    db = FakeDB(garmin_webhook_jobs=[])
    assert garmin_official.enqueue_purge_followup(
        db, "ath-1", "gen-1", _CONNECTED_AT, activities=True, health=True, reason="user"
    )
    [job] = db.tables["garmin_webhook_jobs"]
    db.fail_tables["oauth_tokens"] = "db down"
    assert asyncio.run(jobs._run_and_finish(db, {**job, "attempts": 1})) == "retry"
    assert db.tables["garmin_webhook_jobs"][0]["last_error"] == "RuntimeError"


def test_disconnect_still_purges_when_the_followup_cant_be_queued():
    db = FakeDB(oauth_tokens=[_official_row()], **_garmin_data())
    db.fail_tables["garmin_webhook_jobs"] = "queue down"
    asyncio.run(garmin_official.disconnect(db, "ath-1", call_garmin=False))
    assert db.tables["oauth_tokens"] == []
    assert not any(w["source"] == "garmin" and w["athlete_id"] == "ath-1" for w in db.tables["workouts"])


def test_connection_state_tells_a_failed_read_from_gone():
    db = FakeDB(oauth_tokens=[_official_row(connection_id="gen-1", granted_permissions=["ACTIVITY_EXPORT"])])
    cs = garmin_official.connection_state
    assert cs(db, "ath-1", "gen-1", "ACTIVITY_EXPORT") is True
    assert cs(db, "ath-1", "gen-1", "HEALTH_EXPORT") is False
    assert cs(db, "ath-1", "gen-2", None) is False
    assert cs(db, "ath-1", garmin_official.ANY_CONNECTION, "ACTIVITY_EXPORT") is True
    db.fail_tables["oauth_tokens"] = "db down"
    assert cs(db, "ath-1", "gen-1", None) is None
    assert garmin_official.still_connected(db, "ath-1", "gen-1") is False  # pre-write: unknown = don't write
