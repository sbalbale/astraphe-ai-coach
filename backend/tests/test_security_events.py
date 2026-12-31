"""Security audit log (security_events) and the admin MFA (aal2) requirement."""

from __future__ import annotations

import asyncio
import base64
import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.config import settings
from app.dependencies import (
    ADMIN_MFA_REQUIRED_DETAIL,
    get_admin_db,
    get_user_db,
    require_admin_mfa,
    session_has_mfa,
)
from app.main import app
from app.routers import admin as admin_router
from app.services import security_events as se

ADMIN_ID = "11111111-1111-1111-1111-111111111111"
USER_ID = "22222222-2222-2222-2222-222222222222"
MIGRATION = (
    Path(__file__).resolve().parents[2] / "supabase" / "migrations" / "20261231160000_security_events.sql"
)


def _jwt(claims: dict) -> str:
    def enc(obj) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{enc({'alg': 'ES256'})}.{enc(claims)}.sig"


AAL1 = _jwt({"sub": ADMIN_ID, "aal": "aal1"})
AAL2 = _jwt({"sub": ADMIN_ID, "aal": "aal2"})
MCP_AAL2 = _jwt({"sub": ADMIN_ID, "aal": "aal2", "client_id": "some-mcp-client"})


class _RecordingDB:
    """Service-role client stand-in: records inserts, serves admin auth calls."""

    def __init__(self, fail_inserts: bool = False):
        self.inserts: list[tuple[str, dict]] = []
        self.fail_inserts = fail_inserts
        self.auth = MagicMock()
        user = SimpleNamespace(
            id=USER_ID, email="u@example.com", created_at="2026-01-01", app_metadata={}, user_metadata={}
        )
        self.auth.admin.list_users.return_value = [user]
        self.auth.admin.update_user_by_id.return_value = SimpleNamespace(user=user)

    def table(self, name: str):
        db = self
        chain = MagicMock()

        def insert(row):
            db.inserts.append((name, row))
            q = MagicMock()
            if db.fail_inserts:
                q.execute.side_effect = RuntimeError("db down")
            return q

        chain.insert.side_effect = insert
        return chain

    def events(self) -> list[dict]:
        return [row for table, row in self.inserts if table == "security_events"]


def _user_db(is_admin: bool):
    db = MagicMock()
    db.auth.get_user.return_value = SimpleNamespace(
        user=SimpleNamespace(id=ADMIN_ID, app_metadata={"is_admin": is_admin})
    )
    return db


@pytest.fixture(autouse=True)
def fresh_denied_window():
    admin_router._denied_recently.clear()
    yield
    admin_router._denied_recently.clear()


@pytest.fixture
def mfa_on(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_REQUIRE_MFA", True)


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


def test_record_writes_one_sanitized_row():
    db = _RecordingDB()
    ok = se.record_security_event_sync(
        db,
        "admin.user_updated",
        actor_user_id=ADMIN_ID,
        subject_user_id=USER_ID,
        details={"fields": {"tier", "is_admin"}, "note": "x" * 500, "n": 3, "none": None},
    )
    assert ok is True
    [row] = db.events()
    assert row["event_type"] == "admin.user_updated"
    assert row["actor_user_id"] == ADMIN_ID
    assert row["subject_user_id"] == USER_ID
    assert row["source"] == "backend"
    assert sorted(row["details"]["fields"]) == ["is_admin", "tier"]
    assert len(row["details"]["note"]) == 200
    assert row["details"]["n"] == 3


def test_malformed_ids_go_to_details_not_the_uuid_columns():
    db = _RecordingDB()
    se.record_security_event_sync(db, "admin.user_viewed", actor_user_id="admin-1", subject_user_id="not-a-uuid")
    [row] = db.events()
    assert row["actor_user_id"] is None and row["subject_user_id"] is None
    assert row["details"] == {"actor_raw": "admin-1", "subject_raw": "not-a-uuid"}


@pytest.mark.parametrize("bad", ["", "admin", "Admin.Thing", "admin.thing; drop table", "admin..x"])
def test_invalid_event_type_is_not_recorded(bad):
    db = _RecordingDB()
    assert se.record_security_event_sync(db, bad) is False
    assert db.events() == []


def test_event_type_pattern_matches_the_migration_check():
    sql = MIGRATION.read_text()
    assert se._EVENT_TYPE.pattern in sql


def test_failed_insert_never_raises(caplog):
    db = _RecordingDB(fail_inserts=True)
    assert se.record_security_event_sync(db, "admin.users_listed", actor_user_id=ADMIN_ID) is False
    assert any(r.levelname == "ERROR" and "not stored" in r.getMessage() for r in caplog.records)


def test_async_record_times_out_instead_of_hanging(monkeypatch):
    import time

    class SlowDB(_RecordingDB):
        def table(self, name):
            time.sleep(0.3)
            return super().table(name)

    monkeypatch.setattr(se, "_INSERT_TIMEOUT_S", 0.05)
    assert asyncio.run(se.record_security_event(SlowDB(), "admin.users_listed")) is False


def test_security_log_line_carries_the_event_fields(caplog):
    caplog.set_level("INFO", logger="app.security")
    se.record_security_event_sync(_RecordingDB(), "admin.users_listed", actor_user_id=ADMIN_ID, details={"page": 1})
    [rec] = [r for r in caplog.records if r.name == "app.security"]
    assert rec.event_type == "admin.users_listed"
    assert rec.actor_user_id == ADMIN_ID
    assert rec.details == {"page": 1}


# ---------------------------------------------------------------------------
# aal2 helpers
# ---------------------------------------------------------------------------


def test_session_has_mfa_only_for_aal2():
    assert session_has_mfa({"aal": "aal2"})
    assert not session_has_mfa({"aal": "aal1"})
    assert not session_has_mfa({})


def test_require_admin_mfa_respects_the_setting(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_REQUIRE_MFA", True)
    require_admin_mfa(AAL2)
    with pytest.raises(HTTPException) as e:
        require_admin_mfa(AAL1)
    assert e.value.status_code == 403 and e.value.detail == ADMIN_MFA_REQUIRED_DETAIL
    with pytest.raises(HTTPException):
        require_admin_mfa("not-a-jwt")
    monkeypatch.setattr(settings, "ADMIN_REQUIRE_MFA", False)
    require_admin_mfa(AAL1)


def test_admin_mfa_is_required_by_default():
    from app.config import Settings

    assert Settings.model_fields["ADMIN_REQUIRE_MFA"].default is True


# ---------------------------------------------------------------------------
# End to end through the app: real get_admin_user, mocked Supabase
# ---------------------------------------------------------------------------


@pytest.fixture
def api():
    state: dict = {"admin_db": _RecordingDB(), "user_db": _user_db(is_admin=True)}
    app.dependency_overrides[get_user_db] = lambda: state["user_db"]
    app.dependency_overrides[get_admin_db] = lambda: state["admin_db"]
    with TestClient(app) as c:
        yield c, state
    app.dependency_overrides = {}


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def test_admin_with_aal1_session_is_refused_and_audited(api, mfa_on):
    client, state = api
    res = client.get("/v1/admin/users", headers=_auth(AAL1))
    assert res.status_code == 403
    assert res.json()["detail"] == ADMIN_MFA_REQUIRED_DETAIL
    assert [e["event_type"] for e in state["admin_db"].events()] == ["admin.mfa_required"]
    assert state["admin_db"].events()[0]["actor_user_id"] == ADMIN_ID
    state["admin_db"].auth.admin.list_users.assert_not_called()


def test_admin_with_aal2_session_lists_users_and_is_audited(api, mfa_on):
    client, state = api
    res = client.get("/v1/admin/users?page=2&per_page=10", headers=_auth(AAL2))
    assert res.status_code == 200
    [event] = state["admin_db"].events()
    assert event["event_type"] == "admin.users_listed"
    assert event["actor_user_id"] == ADMIN_ID
    assert event["details"] == {"page": 2, "per_page": 10}


def test_aal1_allowed_when_mfa_requirement_is_off(api, monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_REQUIRE_MFA", False)
    client, state = api
    assert client.get("/v1/admin/users", headers=_auth(AAL1)).status_code == 200
    assert [e["event_type"] for e in state["admin_db"].events()] == ["admin.users_listed"]


def test_non_admin_is_refused_and_audited(api, mfa_on):
    client, state = api
    state["user_db"] = _user_db(is_admin=False)
    res = client.get("/v1/admin/users", headers=_auth(AAL2))
    assert res.status_code == 403
    assert res.json()["detail"] == "Admin access required"
    assert [e["event_type"] for e in state["admin_db"].events()] == ["admin.access_denied"]


def test_mcp_token_is_refused_even_with_aal2_and_audited(api, mfa_on):
    client, state = api
    res = client.get("/v1/admin/users", headers=_auth(MCP_AAL2))
    assert res.status_code == 403
    state["admin_db"].auth.admin.list_users.assert_not_called()
    [event] = state["admin_db"].events()
    assert event["event_type"] == "admin.access_denied"
    assert event["details"] == {"reason": "third_party_token", "account_is_admin": True}


def test_repeated_non_admin_refusals_are_recorded_once_per_window(api, mfa_on):
    client, state = api
    state["user_db"] = _user_db(is_admin=False)
    for _ in range(5):
        assert client.get("/v1/admin/users", headers=_auth(AAL2)).status_code == 403
    assert len(state["admin_db"].events()) == 1


def test_token_with_no_user_is_401_not_500(api, mfa_on):
    client, state = api
    state["user_db"].auth.get_user.return_value = SimpleNamespace(user=None)
    assert client.get("/v1/admin/users", headers=_auth(AAL2)).status_code == 401
    assert state["admin_db"].events() == []


def test_failed_premium_approval_is_still_audited(api, mfa_on, monkeypatch):
    from app.services import premium_requests as pr

    async def _noop(_uid):
        return None

    def boom(*_a, **_k):
        raise RuntimeError("marking the request failed after the tier was saved")

    monkeypatch.setattr(admin_router, "invalidate_user_config", _noop)
    monkeypatch.setattr(admin_router, "_premium_request_user_id", lambda _db, _rid: USER_ID)
    monkeypatch.setattr(pr, "decide", boom)
    client, state = api
    rid = "33333333-3333-3333-3333-333333333333"
    res = client.post(f"/v1/admin/premium-requests/{rid}/approve", headers=_auth(AAL2))
    assert res.status_code == 500
    [event] = state["admin_db"].events()
    assert event["event_type"] == "admin.premium_request_approved"
    assert event["subject_user_id"] == USER_ID
    assert event["details"] == {"request_id": rid, "outcome": "error"}


def test_patch_user_records_the_change(api, mfa_on, monkeypatch):
    async def _noop(_uid):
        return None

    monkeypatch.setattr(admin_router, "invalidate_user_config", _noop)
    client, state = api
    res = client.patch(f"/v1/admin/users/{USER_ID}", json={"is_admin": True}, headers=_auth(AAL2))
    assert res.status_code == 200
    [event] = state["admin_db"].events()
    assert event["event_type"] == "admin.user_updated"
    assert event["subject_user_id"] == USER_ID
    assert event["details"]["fields"] == ["is_admin"]
    assert event["details"]["is_admin"] is True


def test_audit_failure_does_not_block_the_admin_action(api, mfa_on):
    client, state = api
    state["admin_db"] = _RecordingDB(fail_inserts=True)
    assert client.get("/v1/admin/users", headers=_auth(AAL2)).status_code == 200


# ---------------------------------------------------------------------------
# Migration: static checks (no local database in CI)
# ---------------------------------------------------------------------------


def test_migration_is_append_only_and_locked_down():
    sql = MIGRATION.read_text().lower()
    assert "alter table public.security_events enable row level security" in sql
    assert "revoke all on public.security_events from public, anon, authenticated" in sql
    assert "grant select, insert on public.security_events to service_role" in sql
    # Nothing grants UPDATE/DELETE/TRUNCATE on the table.
    assert not re.search(r"grant[^;]*(update|delete|truncate)[^;]*on public\.security_events", sql)
    assert "before update or delete on public.security_events" in sql
    assert "before truncate on public.security_events" in sql
    assert "interval '365 days'" in sql
    # No permissive policies (only the restrictive OAuth write guard): API roles get nothing.
    assert "create policy" not in sql
    # Helper functions aren't callable through PostgREST by API roles.
    assert "revoke all on function public.log_security_event(text, uuid, uuid, jsonb) from public, anon, authenticated" in sql
