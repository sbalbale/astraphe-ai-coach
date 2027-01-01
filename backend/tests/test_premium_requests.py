"""/upgrade backend: the one free trial, premium requests, admin decisions, the admin email,
and athlete_has_premium for background coach notes."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.dependencies import get_admin_db, get_current_athlete
from app.main import app
from app.routers import account as account_router
from app.routers import admin as admin_router
from app.services import premium_requests as pr
from app.services import resend_service, tiers


# --- fakes -----------------------------------------------------------------------------------

class _Query:
    def __init__(self, db, table):
        self.db, self.table, self.filters, self.op, self.payload = db, table, [], "select", None
        self._limit, self._order = None, None

    def select(self, *_a, **_k):
        return self

    def insert(self, payload):
        self.op, self.payload = "insert", payload
        return self

    def update(self, payload):
        self.op, self.payload = "update", payload
        return self

    def eq(self, col, val):
        self.filters.append((col, val))
        return self

    def order(self, col, desc=False):
        self._order = (col, desc)
        return self

    def limit(self, n):
        self._limit = n
        return self

    def _match(self, row):
        return all(row.get(c) == v for c, v in self.filters)

    def execute(self):
        rows = self.db.rows.setdefault(self.table, [])
        if self.op == "insert":
            if self.db.fail_insert:
                raise RuntimeError("duplicate key value violates unique constraint")
            n = len(rows) + 1
            row = {
                "id": f"00000000-0000-0000-0000-{n:012d}",
                "created_at": f"2026-12-07T10:00:{n:02d}+00:00",
                "decided_at": None,
                "decided_by": None,
                **self.payload,
            }
            rows.append(row)
            return SimpleNamespace(data=[dict(row)])
        hits = [r for r in rows if self._match(r)]
        if self.op == "update":
            for r in hits:
                r.update(self.payload)
            return SimpleNamespace(data=[dict(r) for r in hits])
        if self._order:
            col, desc = self._order
            hits = sorted(hits, key=lambda r: str(r.get(col) or ""), reverse=desc)
        if self._limit is not None:
            hits = hits[: self._limit]
        return SimpleNamespace(data=[dict(r) for r in hits])


class _Db:
    def __init__(self, users=None):
        self.rows: dict[str, list[dict]] = {"athletes": [{"id": "ath-1", "user_id": "u1", "display_name": "Jo <Rider>"}]}
        self.fail_insert = False
        self.users = users or {}
        self.metadata_updates: list[tuple[str, dict]] = []
        self.auth = MagicMock()

        def update_user_by_id(uid, attrs):
            self.metadata_updates.append((uid, attrs))
            u = self.users.get(uid) or _user(uid=uid)
            u.app_metadata = {**(u.app_metadata or {}), **attrs.get("app_metadata", {})}
            self.users[uid] = u
            return SimpleNamespace(user=u)

        self.auth.admin.update_user_by_id.side_effect = update_user_by_id
        self.auth.admin.get_user_by_id.side_effect = lambda uid: SimpleNamespace(user=self.users[uid])

    def table(self, name):
        return _Query(self, name)


def _user(uid="u1", meta=None, created_at="2026-01-01T00:00:00Z", email="jo@example.com"):
    return SimpleNamespace(id=uid, app_metadata=dict(meta or {}), created_at=created_at, email=email, user_metadata={})


FUTURE = (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
PAST = "2026-01-15T00:00:00Z"


@pytest.fixture
def api():
    state = {"user": _user(meta={"tier": "free"}), "db": _Db()}
    app.dependency_overrides[account_router.get_current_auth_user] = lambda: state["user"]
    app.dependency_overrides[get_current_athlete] = lambda: "ath-1"
    app.dependency_overrides[get_admin_db] = lambda: state["db"]
    with TestClient(app) as c:
        c.state = state
        yield c
    app.dependency_overrides = {}


# --- tiers -----------------------------------------------------------------------------------

def test_trial_used_counts_the_signup_trial():
    assert tiers.trial_used({"tier": "free", "trial_ends_at": PAST})  # expired signup trial
    assert tiers.trial_used({"tier": "trial"})
    assert tiers.trial_used({"tier": "free", "trial_used": True})
    assert not tiers.trial_used({"tier": "free"})
    assert not tiers.trial_used(None)


def test_trial_eligible():
    assert tiers.trial_eligible({"tier": "free"})
    assert not tiers.trial_eligible({"tier": "premium"})
    assert not tiers.trial_eligible({"tier": "free", "trial_ends_at": PAST})


def _premium_db(meta, created_at="2026-01-01T00:00:00Z"):
    db = _Db(users={"u1": _user(meta=meta, created_at=created_at)})
    return db


def test_athlete_has_premium_reads_gotrue_not_the_mirror():
    assert tiers.athlete_has_premium(_premium_db({"tier": "premium"}), "ath-1")
    assert tiers.athlete_has_premium(_premium_db({"tier": "trial", "trial_ends_at": FUTURE}), "ath-1")
    assert not tiers.athlete_has_premium(_premium_db({"tier": "trial", "trial_ends_at": PAST}), "ath-1")
    assert not tiers.athlete_has_premium(_premium_db({"tier": "free"}), "ath-1")
    assert not tiers.athlete_has_premium(_premium_db({"tier": "premium"}), "no-such-athlete")


def test_athlete_has_premium_fails_closed():
    db = MagicMock()
    db.table.side_effect = RuntimeError("db down")
    assert tiers.athlete_has_premium(db, "ath-1") is False


# --- POST /v1/account/trial ------------------------------------------------------------------

def test_trial_starts_for_an_eligible_account(api):
    res = api.post("/v1/account/trial")
    assert res.status_code == 200
    body = res.json()
    assert body["tier"] == "trial" and body["started"] is True and body["trial_eligible"] is False
    assert body["trial_ends_at"].endswith("Z")
    uid, attrs = api.state["db"].metadata_updates[0]
    meta = attrs["app_metadata"]
    assert uid == "u1" and meta["tier"] == "trial" and meta["trial_used"] is True and meta["trial_ends_at"]


def test_trial_refused_after_the_signup_trial(api):
    api.state["user"] = _user(meta={"tier": "free", "trial_ends_at": PAST})
    res = api.post("/v1/account/trial")
    assert res.status_code == 409
    assert res.json()["detail"] == "Your free trial has already been used."
    assert api.state["db"].metadata_updates == []


def test_trial_refused_when_marked_used(api):
    api.state["user"] = _user(meta={"tier": "free", "trial_used": True})
    assert api.post("/v1/account/trial").status_code == 409


def test_trial_is_idempotent_while_active(api):
    api.state["user"] = _user(meta={"tier": "trial", "trial_ends_at": FUTURE, "trial_used": True})
    res = api.post("/v1/account/trial")
    assert res.status_code == 200
    assert res.json()["started"] is False and res.json()["trial_ends_at"] == FUTURE
    assert api.state["db"].metadata_updates == []


def test_trial_refused_for_premium(api):
    api.state["user"] = _user(meta={"tier": "premium"})
    assert api.post("/v1/account/trial").status_code == 409


def test_trial_twice_in_a_row(api):
    assert api.post("/v1/account/trial").json()["started"] is True
    api.state["user"] = api.state["db"].users["u1"]  # the session now carries the trial
    assert api.post("/v1/account/trial").json()["started"] is False


# --- premium requests ------------------------------------------------------------------------

def test_request_is_created_once_and_emails_the_admin_once(api):
    with patch.object(pr, "send_admin_email", AsyncMock(return_value=True)) as send:
        first = api.post("/v1/account/premium-request", json={"note": "Training for a 70.3"})
        again = api.post("/v1/account/premium-request", json={"note": "please"})
    assert first.status_code == 201 and first.json()["created"] is True
    req = first.json()["request"]
    assert req["status"] == "pending" and req["note"] == "Training for a 70.3" and req["created_at"]
    assert set(req) == {"id", "status", "note", "created_at", "decided_at"}
    assert again.status_code == 200 and again.json()["created"] is False
    assert again.json()["request"]["id"] == req["id"]
    assert len(api.state["db"].rows["premium_requests"]) == 1
    send.assert_awaited_once()
    subject, text, html = send.await_args.args
    assert subject == "Premium request from jo@example.com"
    assert req["id"] in text and f"premium_requests.py approve {req['id']}" in text
    assert "Jo &lt;Rider&gt;" in html


def test_request_without_a_body(api):
    with patch.object(pr, "send_admin_email", AsyncMock(return_value=True)):
        res = api.post("/v1/account/premium-request")
    assert res.status_code == 201 and res.json()["request"]["note"] is None


def test_request_note_too_long(api):
    assert api.post("/v1/account/premium-request", json={"note": "x" * 501}).status_code == 422


def test_request_refused_with_premium_access(api):
    api.state["user"] = _user(meta={"tier": "trial", "trial_ends_at": FUTURE})
    assert api.post("/v1/account/premium-request").status_code == 409
    api.state["user"] = _user(meta={"tier": "premium"})
    assert api.post("/v1/account/premium-request").status_code == 409


def test_email_failure_does_not_break_the_request(api, monkeypatch):
    monkeypatch.setattr(settings, "EMAIL_DELIVERY", "resend")
    monkeypatch.setattr(settings, "RESEND_API_KEY", "re_test")
    monkeypatch.setattr(settings, "RESEND_FROM_EMAIL", "Astraphe AI <n@example.com>")
    monkeypatch.setattr(settings, "ADMIN_NOTIFY_EMAIL", "admin@example.com")
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.post = AsyncMock(side_effect=RuntimeError("resend down"))
    with patch.object(resend_service.httpx, "AsyncClient", return_value=client):
        res = api.post("/v1/account/premium-request")
    assert res.status_code == 201
    client.post.assert_awaited_once()


def test_insert_race_returns_the_other_pending_request():
    db = _Db()
    db.rows["premium_requests"] = []
    user = _user(meta={"tier": "free"})
    real_insert = _Query.insert

    def racing_insert(self, payload):  # the other request lands first, then ours hits the index
        db.rows["premium_requests"].append({"id": "other", "user_id": "u1", "status": "pending", "created_at": "x"})
        db.fail_insert = True
        return real_insert(self, payload)

    with patch.object(_Query, "insert", racing_insert):
        row, created = pr.create_request(db, user, "ath-1", None)
    assert row["id"] == "other" and created is False


def test_get_latest_request_and_upgrade_status(api):
    assert api.get("/v1/account/premium-request").json() == {"status": "success", "request": None}
    status = api.get("/v1/account/upgrade-status").json()
    assert status == {"status": "success", "tier": "free", "trial_ends_at": None, "trial_eligible": True, "premium_request": None}
    with patch.object(pr, "send_admin_email", AsyncMock(return_value=True)):
        made = api.post("/v1/account/premium-request").json()["request"]
    assert api.get("/v1/account/premium-request").json()["request"] == made
    assert api.get("/v1/account/upgrade-status").json()["premium_request"] == made


def test_upgrade_status_for_an_active_trial(api):
    api.state["user"] = _user(meta={"tier": "trial", "trial_ends_at": FUTURE})
    status = api.get("/v1/account/upgrade-status").json()
    assert status["tier"] == "trial" and status["trial_ends_at"] == FUTURE and status["trial_eligible"] is False


def test_account_auth_dependency_maps_errors():
    from fastapi import HTTPException

    creds = SimpleNamespace(credentials="tok")
    with patch.object(account_router, "_auth_get_user", AsyncMock(side_effect=RuntimeError("network blip"))):
        with pytest.raises(HTTPException) as e:
            asyncio.run(account_router.get_current_auth_user(credentials=creds, db=MagicMock()))
    assert e.value.status_code == 503
    with patch.object(account_router, "_auth_get_user", AsyncMock(side_effect=RuntimeError("invalid JWT"))):
        with pytest.raises(HTTPException) as e:
            asyncio.run(account_router.get_current_auth_user(credentials=creds, db=MagicMock()))
    assert e.value.status_code == 401


# --- admin -----------------------------------------------------------------------------------

@pytest.fixture
def admin_api():
    db = _Db(users={"u1": _user(meta={"tier": "free", "trial_ends_at": PAST})})
    db.rows["premium_requests"] = [
        {"id": "11111111-1111-1111-1111-111111111111", "user_id": "u1", "athlete_id": "ath-1", "email": "jo@example.com",
         "note": None, "status": "pending", "created_at": "2026-12-07T10:00:00+00:00", "decided_at": None, "decided_by": None},
        {"id": "22222222-2222-2222-2222-222222222222", "user_id": "u2", "athlete_id": None, "email": "b@example.com",
         "note": None, "status": "declined", "created_at": "2026-12-06T10:00:00+00:00", "decided_at": "x", "decided_by": None},
    ]
    app.dependency_overrides[admin_router.get_admin_user] = lambda: {"user_id": "admin-1"}
    app.dependency_overrides[get_admin_db] = lambda: db
    with TestClient(app) as c:
        c.db = db
        yield c
    app.dependency_overrides = {}


def test_admin_lists_pending_by_default(admin_api):
    rows = admin_api.get("/v1/admin/premium-requests").json()["requests"]
    assert [r["status"] for r in rows] == ["pending"]
    assert len(admin_api.get("/v1/admin/premium-requests?status=all").json()["requests"]) == 2
    assert admin_api.get("/v1/admin/premium-requests?status=nope").status_code == 400


def test_admin_approve_sets_premium(admin_api):
    res = admin_api.post("/v1/admin/premium-requests/11111111-1111-1111-1111-111111111111/approve")
    assert res.status_code == 200
    body = res.json()
    assert body["request"]["status"] == "approved" and body["request"]["decided_by"] == "admin-1"
    assert body["request"]["decided_at"]
    assert body["user"]["config"]["tier"] == "premium"
    assert admin_api.db.users["u1"].app_metadata["tier"] == "premium"
    # Decided once.
    assert admin_api.post("/v1/admin/premium-requests/11111111-1111-1111-1111-111111111111/approve").status_code == 409


def test_admin_decline_keeps_the_tier(admin_api):
    res = admin_api.post("/v1/admin/premium-requests/11111111-1111-1111-1111-111111111111/decline")
    assert res.status_code == 200 and res.json()["request"]["status"] == "declined"
    assert "user" not in res.json()
    assert admin_api.db.metadata_updates == []


def test_admin_unknown_request(admin_api):
    assert admin_api.post("/v1/admin/premium-requests/33333333-3333-3333-3333-333333333333/approve").status_code == 404
    assert admin_api.post("/v1/admin/premium-requests/not-a-uuid/approve").status_code == 422


def test_admin_routes_need_admin():
    with TestClient(app) as c:
        assert c.get("/v1/admin/premium-requests").status_code in (401, 403)


# --- email -----------------------------------------------------------------------------------

def _http_client():
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    client.post = AsyncMock(return_value=SimpleNamespace(raise_for_status=lambda: None))
    return client


@pytest.fixture
def email_settings(monkeypatch):
    for k in ("EMAIL_DELIVERY", "RESEND_FROM_EMAIL", "ADMIN_NOTIFY_EMAIL"):
        monkeypatch.setattr(settings, k, None)
    monkeypatch.setattr(settings, "RESEND_API_KEY", "re_test")
    monkeypatch.setattr(settings, "MAILPIT_URL", "http://mailpit.test:8025")
    return monkeypatch


def test_email_off_without_a_sender(email_settings):
    assert resend_service.email_delivery() == "off"
    client = _http_client()
    with patch.object(resend_service.httpx, "AsyncClient", return_value=client):
        assert asyncio.run(resend_service.send_admin_email("s", "t")) is False
    client.post.assert_not_called()


def test_resend_skipped_without_admin_address(email_settings):
    email_settings.setattr(settings, "RESEND_FROM_EMAIL", "Astraphe AI <n@example.com>")
    assert resend_service.email_delivery() == "resend"
    client = _http_client()
    with patch.object(resend_service.httpx, "AsyncClient", return_value=client):
        assert asyncio.run(resend_service.send_admin_email("s", "t")) is False
    client.post.assert_not_called()


def test_resend_sends_when_configured(email_settings):
    email_settings.setattr(settings, "RESEND_FROM_EMAIL", "Astraphe AI <n@example.com>")
    email_settings.setattr(settings, "ADMIN_NOTIFY_EMAIL", "admin@example.com")
    client = _http_client()
    with patch.object(resend_service.httpx, "AsyncClient", return_value=client):
        assert asyncio.run(resend_service.send_admin_email("Subj", "Text", "<p>h</p>")) is True
    url = client.post.await_args.args[0]
    kw = client.post.await_args.kwargs
    assert url == resend_service.RESEND_EMAILS_URL
    assert kw["json"] == {"from": "Astraphe AI <n@example.com>", "to": ["admin@example.com"], "subject": "Subj", "text": "Text", "html": "<p>h</p>"}
    assert kw["headers"]["Authorization"] == "Bearer re_test"


def test_mailpit_needs_no_real_addresses(email_settings):
    email_settings.setattr(settings, "EMAIL_DELIVERY", "mailpit")
    client = _http_client()
    with patch.object(resend_service.httpx, "AsyncClient", return_value=client):
        assert asyncio.run(resend_service.send_admin_email("Subj", "Text", "<p>h</p>")) is True
    url = client.post.await_args.args[0]
    body = client.post.await_args.kwargs["json"]
    assert url == "http://mailpit.test:8025/api/v1/send"
    assert body["From"] == {"Email": "no-reply@astraphe.test", "Name": "Astraphe AI"}
    assert body["To"] == [{"Email": "admin@astraphe.test"}]
    assert body["Subject"] == "Subj" and body["Text"] == "Text" and body["HTML"] == "<p>h</p>"
    assert "headers" not in client.post.await_args.kwargs  # the Resend key never goes to Mailpit


def test_email_off_explicitly(email_settings):
    email_settings.setattr(settings, "EMAIL_DELIVERY", "off")
    email_settings.setattr(settings, "RESEND_FROM_EMAIL", "Astraphe AI <n@example.com>")
    email_settings.setattr(settings, "ADMIN_NOTIFY_EMAIL", "admin@example.com")
    client = _http_client()
    with patch.object(resend_service.httpx, "AsyncClient", return_value=client):
        assert asyncio.run(resend_service.send_admin_email("s", "t")) is False
    client.post.assert_not_called()


def test_admin_email_escapes_the_note():
    req = {"id": "r1", "email": "jo@example.com", "note": "<script>alert(1)</script>", "created_at": "2026-12-07T10:00:00Z"}
    subject, text, html = pr.admin_email(req, _user(meta={"tier": "free", "trial_ends_at": PAST}), "Jo")
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "trial ended 2026-01-15" in text and "Tier: free" in text
    assert "python scripts/premium_requests.py decline r1" in text
