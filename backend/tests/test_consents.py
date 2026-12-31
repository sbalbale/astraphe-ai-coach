"""Consents (routers/consents.py, dependencies.require_consents) and the minimum-age rule."""

from __future__ import annotations

import itertools
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app.dependencies import (
    get_admin_db,
    get_current_athlete,
    get_current_user_email,
    get_user_config,
    get_user_db,
    require_ai_rate_limit,
)
from app.main import app
from app.models.consent import CONSENT_VERSIONS, age_band, age_on, latest_today
from app.services import consents as consent_service

pytestmark = pytest.mark.real_consents

ATHLETE = "athlete-1"
_ids = itertools.count(1)


class _Query:
    def __init__(self, db: "_FakeDb", table: str):
        self.db, self.table, self.filters, self.op, self.payload = db, table, [], "select", None

    # filters
    def eq(self, col, val):
        self.filters.append(lambda r: r.get(col) == val)
        return self

    def is_(self, col, val):
        assert val == "null"
        self.filters.append(lambda r: r.get(col) is None)
        return self

    def in_(self, col, vals):
        self.filters.append(lambda r: r.get(col) in vals)
        return self

    def select(self, *_a, **_k):
        return self

    def limit(self, *_a):
        return self

    def maybe_single(self):
        return self

    def order(self, *_a, **_k):
        return self

    # writes
    def insert(self, row):
        self.op, self.payload = "insert", row
        return self

    def update(self, payload):
        self.op, self.payload = "update", payload
        return self

    def delete(self):
        self.op = "delete"
        return self

    def execute(self):
        if self.table in self.db.fail_tables:
            raise RuntimeError("db down")
        rows = self.db.tables.setdefault(self.table, [])
        if self.op == "insert":
            row = {"id": f"row-{next(_ids)}", "withdrawn_at": None, "granted_at": "2026-12-31T00:00:00Z", **self.payload}
            rows.append(row)
            return SimpleNamespace(data=[row])
        hit = [r for r in rows if all(f(r) for f in self.filters)]
        if self.op == "update":
            for r in hit:
                r.update(self.payload)
        elif self.op == "delete":
            self.db.tables[self.table] = [r for r in rows if r not in hit]
        return SimpleNamespace(data=[dict(r) for r in hit])


class _FakeDb:
    def __init__(self, dob: str | None = None, consents: list[dict] | None = None):
        self.tables = {
            "athletes": [{"id": ATHLETE, "user_id": "user-1", "date_of_birth": dob}],
            "athlete_consents": [
                {"id": f"row-{next(_ids)}", "athlete_id": ATHLETE, "withdrawn_at": None, "source": "signup", **c}
                for c in (consents or [])
            ],
            "oauth_tokens": [{"athlete_id": ATHLETE, "provider": "garmin"}],
        }
        self.fail_tables: set[str] = set()

    def table(self, name):
        return _Query(self, name)

    def active(self):
        return {r["kind"]: r["version"] for r in self.tables["athlete_consents"] if r["withdrawn_at"] is None}


def _all_current(*, minor: bool = False) -> list[dict]:
    kinds = ["terms", "privacy", "health_data", "ai_processing", "us_resident"] + (["parental_consent"] if minor else [])
    return [{"kind": k, "version": CONSENT_VERSIONS[k]} for k in kinds]


def _years_ago(years: int, days: int = 0) -> str:
    t = latest_today()
    return (date(t.year - years, t.month, min(t.day, 28)) + timedelta(days=days)).isoformat()


@pytest.fixture
def make_client():
    clients = []

    def _make(db: _FakeDb):
        app.dependency_overrides[get_current_athlete] = lambda: ATHLETE
        app.dependency_overrides[get_user_db] = lambda: db
        app.dependency_overrides[get_admin_db] = lambda: db
        app.dependency_overrides[get_current_user_email] = lambda: None
        c = TestClient(app)
        c.__enter__()
        clients.append(c)
        return c

    yield _make
    for c in clients:
        c.__exit__(None, None, None)
    app.dependency_overrides = {}


# ---------------------------------------------------------------------------
# age helpers
# ---------------------------------------------------------------------------


def test_age_on_counts_birthday():
    assert age_on(date(2010, 6, 15), date(2023, 6, 14)) == 12
    assert age_on(date(2010, 6, 15), date(2023, 6, 15)) == 13


def test_age_band():
    today = date(2026, 12, 31)
    assert age_band(None, today) is None
    assert age_band(date(2014, 1, 1), today) == "under_minimum"
    assert age_band(date(2013, 12, 31), today) == "minor"
    assert age_band(date(2008, 12, 31), today) == "adult"


# ---------------------------------------------------------------------------
# GET / POST / DELETE
# ---------------------------------------------------------------------------


def test_status_for_existing_user_without_consents(make_client):
    db = _FakeDb(dob="1990-01-01")
    res = make_client(db).get("/v1/consents")
    assert res.status_code == 200
    body = res.json()
    assert body["complete"] is False
    assert set(body["missing"]) == {"terms", "privacy", "health_data", "ai_processing", "us_resident"}
    assert body["needs_date_of_birth"] is False
    assert body["age_band"] == "adult"


def test_status_without_dob_needs_it(make_client):
    res = make_client(_FakeDb(dob=None, consents=_all_current())).get("/v1/consents")
    body = res.json()
    assert body["missing"] == ["date_of_birth"]
    assert body["needs_date_of_birth"] is True and body["age_band"] is None


def test_grant_all_with_dob_records_current_versions(make_client):
    db = _FakeDb(dob=None)
    res = make_client(db).post(
        "/v1/consents",
        json={
            "kinds": ["terms", "privacy", "health_data", "ai_processing", "us_resident"],
            "source": "signup",
            "date_of_birth": "1990-05-05",
        },
    )
    assert res.status_code == 200, res.text
    assert res.json()["complete"] is True
    assert db.tables["athletes"][0]["date_of_birth"] == "1990-05-05"
    assert db.active() == {k: CONSENT_VERSIONS[k] for k in ["terms", "privacy", "health_data", "ai_processing", "us_resident"]}
    assert all(r["source"] == "signup" for r in db.tables["athlete_consents"])


def test_grant_requires_dob(make_client):
    res = make_client(_FakeDb(dob=None)).post("/v1/consents", json={"kinds": ["terms"]})
    assert res.status_code == 422


def test_outdated_version_is_superseded(make_client):
    db = _FakeDb(dob="1990-01-01", consents=[{"kind": "terms", "version": "2020-01-01"}])
    c = make_client(db)
    assert "terms" in c.get("/v1/consents").json()["missing"]
    res = c.post("/v1/consents", json={"kinds": ["terms"], "source": "reconsent"})
    assert res.status_code == 200
    terms = [r for r in db.tables["athlete_consents"] if r["kind"] == "terms"]
    assert len(terms) == 2
    assert [r["version"] for r in terms if r["withdrawn_at"] is None] == [CONSENT_VERSIONS["terms"]]


def test_minor_needs_parental_consent(make_client):
    db = _FakeDb(dob=None)
    c = make_client(db)
    kinds = ["terms", "privacy", "health_data", "ai_processing", "us_resident"]
    res = c.post("/v1/consents", json={"kinds": kinds, "date_of_birth": _years_ago(15)})
    assert res.status_code == 400
    assert res.json()["detail"]["code"] == "parental_consent_required"
    assert db.active() == {}
    assert db.tables["athletes"][0]["date_of_birth"] is None

    res = c.post("/v1/consents", json={"kinds": kinds + ["parental_consent"], "date_of_birth": _years_ago(15)})
    assert res.status_code == 200
    body = res.json()
    assert body["complete"] is True and body["age_band"] == "minor"
    assert "parental_consent" in db.active()


def test_adult_parental_consent_is_ignored(make_client):
    db = _FakeDb(dob="1990-01-01")
    res = make_client(db).post("/v1/consents", json={"kinds": ["terms", "parental_consent"]})
    assert res.status_code == 200
    assert "parental_consent" not in db.active()


def test_under_13_dob_deletes_account(make_client):
    db = _FakeDb(dob=None)
    db.auth = SimpleNamespace(admin=SimpleNamespace(delete_user=lambda uid: deleted.append(uid)))
    deleted: list[str] = []
    with patch("app.services.account_deletion.revoke_provider_grants", AsyncMock(return_value={})), patch(
        "app.services.account_deletion.delete_storage_objects", return_value={}
    ), patch("app.services.account_deletion.clear_account_caches", AsyncMock()):
        res = make_client(db).post(
            "/v1/consents", json={"kinds": ["terms"], "date_of_birth": _years_ago(12)}
        )
    assert res.status_code == 403
    detail = res.json()["detail"]
    assert detail["code"] == "not_eligible"
    assert "13" not in detail["message"]  # never reveals the cutoff
    assert deleted == ["user-1"]
    assert db.active() == {}
    assert db.tables["athletes"] == []


def test_future_dob_is_422(make_client):
    res = make_client(_FakeDb()).post(
        "/v1/consents", json={"kinds": ["terms"], "date_of_birth": (latest_today() + timedelta(days=2)).isoformat()}
    )
    assert res.status_code == 422


def test_withdraw_ai_processing(make_client):
    db = _FakeDb(dob="1990-01-01", consents=_all_current())
    c = make_client(db)
    res = c.delete("/v1/consents/ai_processing")
    assert res.status_code == 200
    assert res.json()["missing"] == ["ai_processing"]
    assert "ai_processing" not in db.active()
    assert db.tables["oauth_tokens"]  # sync untouched


def test_withdrawn_kind_gates_but_does_not_block(make_client):
    db = _FakeDb(dob="1990-01-01", consents=_all_current())
    c = _gate_client(make_client, db)
    assert c.delete("/v1/consents/ai_processing").json()["blocking"] == []
    status = c.get("/v1/consents").json()
    assert status["withdrawn"] == ["ai_processing"]
    assert status["blocking"] == [] and status["missing"] == ["ai_processing"]
    res = c.post("/v1/coach/message", json={"message": "hi"})
    assert res.status_code == 403
    assert res.json()["detail"]["withdrawn"] is True
    # Granting again clears it.
    assert c.post("/v1/consents", json={"kinds": ["ai_processing"]}).json()["complete"] is True


def test_never_answered_kind_blocks(make_client):
    db = _FakeDb(dob="1990-01-01", consents=[c for c in _all_current() if c["kind"] != "health_data"])
    status = make_client(db).get("/v1/consents").json()
    assert status["blocking"] == ["health_data"]


def test_withdraw_health_data_disconnects_providers(make_client):
    db = _FakeDb(dob="1990-01-01", consents=_all_current())
    with patch("app.services.account_deletion.revoke_provider_grants", AsyncMock(return_value={})) as revoke:
        res = make_client(db).delete("/v1/consents/health_data")
    assert res.status_code == 200
    revoke.assert_awaited_once()
    assert db.tables["oauth_tokens"] == []
    assert "health_data" not in db.active()


def test_terms_cannot_be_withdrawn(make_client):
    db = _FakeDb(dob="1990-01-01", consents=_all_current())
    res = make_client(db).delete("/v1/consents/terms")
    assert res.status_code == 400
    assert "terms" in db.active()


def test_status_read_failure_is_503(make_client):
    db = _FakeDb(dob="1990-01-01")
    db.fail_tables.add("athlete_consents")
    with patch("app.dependencies._TRANSIENT_DB_RETRIES", 1):
        res = make_client(db).get("/v1/consents")
    assert res.status_code == 503


# ---------------------------------------------------------------------------
# Gating
# ---------------------------------------------------------------------------


def _gate_client(make_client, db):
    from tests.conftest import override_get_user_config, override_require_ai_rate_limit

    c = make_client(db)
    app.dependency_overrides[get_user_config] = override_get_user_config
    app.dependency_overrides[require_ai_rate_limit] = override_require_ai_rate_limit
    return c


@pytest.mark.parametrize(
    "method,path",
    [
        ("post", "/v1/coach/message"),
        ("post", "/v1/coach/stream"),
        ("post", "/v1/coach/message/async"),
        ("post", "/v1/coach/initialize"),
        ("get", "/v1/analysis/recovery"),
        ("get", "/v1/analysis/dashboard-summary"),
    ],
)
def test_ai_endpoints_need_consent(make_client, method, path):
    db = _FakeDb(dob="1990-01-01", consents=[c for c in _all_current() if c["kind"] != "ai_processing"])
    c = _gate_client(make_client, db)
    res = c.post(path, json={"message": "hi"}) if method == "post" else c.get(path)
    assert res.status_code == 403, res.text
    detail = res.json()["detail"]
    assert detail["code"] == "consent_required"
    assert detail["missing"] == ["ai_processing"]


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("post", "/v1/sync/garmin/connect", {"username": "a", "password": "b"}),
        ("post", "/v1/sync/intervals-icu/connect", {"api_key": "k", "intervals_athlete_id": "i1"}),
        ("get", "/v1/sync/oauth/whoop/authorize?json_url=true", None),
        ("post", "/v1/sync/whoop/backfill", None),
    ],
)
def test_sync_endpoints_need_health_data_consent(make_client, method, path, body):
    db = _FakeDb(dob="1990-01-01", consents=[c for c in _all_current() if c["kind"] != "health_data"])
    c = _gate_client(make_client, db)
    res = c.post(path, json=body) if method == "post" else c.get(path)
    assert res.status_code == 403, res.text
    assert res.json()["detail"]["missing"] == ["health_data"]


def test_sync_gate_ignores_ai_consent(make_client):
    """Sync needs health-data consent only: no AI consent still lets the gate pass."""
    db = _FakeDb(dob="1990-01-01", consents=[c for c in _all_current() if c["kind"] != "ai_processing"])
    state = consent_service.load_consent_state(db, ATHLETE)
    assert state.missing(("health_data",)) == []
    assert state.missing(("health_data", "ai_processing")) == ["ai_processing"]


def test_minor_without_parental_consent_is_gated():
    db = _FakeDb(dob=_years_ago(16), consents=_all_current())
    state = consent_service.load_consent_state(db, ATHLETE)
    assert state.missing(("health_data",)) == ["parental_consent"]
    db2 = _FakeDb(dob=_years_ago(16), consents=_all_current(minor=True))
    assert consent_service.load_consent_state(db2, ATHLETE).missing() == []


def test_missing_dob_is_gated():
    state = consent_service.load_consent_state(_FakeDb(dob=None, consents=_all_current()), ATHLETE)
    assert state.missing(("health_data",)) == ["date_of_birth"]


def test_fully_consented_passes_gate(make_client):
    """With every consent the gate lets the request through to the handler (anything but 403)."""
    db = _FakeDb(dob="1990-01-01", consents=_all_current())
    res = _gate_client(make_client, db).get("/v1/sync/oauth/whoop/authorize?json_url=true")
    assert res.status_code != 403


# ---------------------------------------------------------------------------
# PATCH /v1/athlete/profile with an under-13 date of birth
# ---------------------------------------------------------------------------


def _recent_token(age_seconds: int = 30) -> str:
    import base64
    import json
    import time

    payload = {"sub": "user-1", "amr": [{"method": "password", "timestamp": int(time.time()) - age_seconds}]}
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"x.{body}.y"


def _deletion_patches(db, deleted):
    from contextlib import ExitStack

    db.auth = SimpleNamespace(admin=SimpleNamespace(delete_user=lambda uid: deleted.append(uid)))
    stack = ExitStack()
    stack.enter_context(patch("app.routers.athlete.get_admin_db", return_value=db))
    stack.enter_context(patch("app.services.account_deletion.revoke_provider_grants", AsyncMock(return_value={})))
    stack.enter_context(patch("app.services.account_deletion.delete_storage_objects", return_value={}))
    stack.enter_context(patch("app.services.account_deletion.clear_account_caches", AsyncMock()))
    stack.enter_context(patch("app.dependencies.invalidate_user_config", AsyncMock()))
    return stack


def test_profile_patch_under_13_deletes_new_account(make_client):
    db = _FakeDb(dob=None)
    deleted: list[str] = []
    c = make_client(db)
    with _deletion_patches(db, deleted):
        res = c.patch("/v1/athlete/profile", json={"date_of_birth": _years_ago(10)})
    assert res.status_code == 403
    assert res.json()["detail"]["code"] == "not_eligible"
    assert deleted == ["user-1"]
    assert db.tables["athletes"] == []


def test_profile_patch_under_13_on_established_account_needs_recent_sign_in(make_client):
    from app.dependencies import REAUTH_REQUIRED_DETAIL

    db = _FakeDb(dob="1990-01-01")
    deleted: list[str] = []
    c = make_client(db)
    with _deletion_patches(db, deleted):
        stale = c.patch(
            "/v1/athlete/profile",
            json={"date_of_birth": _years_ago(10)},
            headers={"Authorization": f"Bearer {_recent_token(age_seconds=3600)}"},
        )
        assert stale.status_code == 401
        assert stale.json()["detail"] == REAUTH_REQUIRED_DETAIL
        assert deleted == [] and db.tables["athletes"][0]["date_of_birth"] == "1990-01-01"

        fresh = c.patch(
            "/v1/athlete/profile",
            json={"date_of_birth": _years_ago(10)},
            headers={"Authorization": f"Bearer {_recent_token()}"},
        )
    assert fresh.status_code == 403
    assert deleted == ["user-1"]


def test_grant_under_13_on_established_account_needs_recent_sign_in(make_client):
    db = _FakeDb(dob="1990-01-01")
    deleted: list[str] = []
    c = make_client(db)
    with _deletion_patches(db, deleted):
        res = c.post("/v1/consents", json={"kinds": ["terms"], "date_of_birth": _years_ago(9)})
    assert res.status_code == 401
    assert deleted == []


def test_regrant_after_failed_insert_is_safe():
    """The superseding update only touches an active row, so a retry after a failed insert works."""
    db = _FakeDb(dob="1990-01-01", consents=[{"kind": "terms", "version": "2020-01-01"}])
    state = consent_service.load_consent_state(db, ATHLETE)
    real_insert = _Query.insert

    def failing_insert(self, row):
        raise RuntimeError("network blip")

    with patch.object(_Query, "insert", failing_insert):
        with pytest.raises(RuntimeError):
            consent_service.record_consents(db, ATHLETE, state, ["terms"], "reconsent")
    assert _Query.insert is real_insert
    state = consent_service.load_consent_state(db, ATHLETE)
    assert consent_service.record_consents(db, ATHLETE, state, ["terms"], "reconsent") == ["terms"]
    assert db.active() == {"terms": CONSENT_VERSIONS["terms"]}


def test_duplicate_active_grant_counts_as_granted():
    db = _FakeDb(dob="1990-01-01")
    state = consent_service.load_consent_state(db, ATHLETE)

    def dup_insert(self, row):
        raise RuntimeError('duplicate key value violates unique constraint "athlete_consents_one_active" (23505)')

    with patch.object(_Query, "insert", dup_insert):
        consent_service.record_consents(db, ATHLETE, state, ["privacy"], "signup")
    assert state.has("privacy")


def test_withdrawn_terms_are_asked_again(make_client):
    """Only health data / AI processing count as a deliberate withdrawal."""
    db = _FakeDb(dob="1990-01-01", consents=_all_current())
    for r in db.tables["athlete_consents"]:
        if r["kind"] == "terms":
            r["withdrawn_at"] = "2026-12-31T01:00:00Z"
    body = make_client(db).get("/v1/consents").json()
    assert body["blocking"] == ["terms"]
    assert body["withdrawn"] == ["terms"]


def test_profile_patch_future_dob_422(make_client):
    c = make_client(_FakeDb(dob="1990-01-01"))
    res = c.patch("/v1/athlete/profile", json={"date_of_birth": (latest_today() + timedelta(days=3)).isoformat()})
    assert res.status_code == 422


def test_background_ai_needs_consent():
    assert consent_service.ai_allowed(_FakeDb(dob="1990-01-01", consents=_all_current()), ATHLETE) is True
    without = [c for c in _all_current() if c["kind"] != "ai_processing"]
    assert consent_service.ai_allowed(_FakeDb(dob="1990-01-01", consents=without), ATHLETE) is False
    broken = _FakeDb(dob="1990-01-01")
    broken.fail_tables.add("athlete_consents")
    assert consent_service.ai_allowed(broken, ATHLETE) is False


def test_debrief_skipped_without_consent():
    import asyncio

    from app.services import coach_notifications as cn

    db = _FakeDb(dob="1990-01-01", consents=[c for c in _all_current() if c["kind"] != "health_data"])
    with patch("app.services.ai_coach.get_coach_response") as llm:
        out = asyncio.run(cn._compose_debrief(db, ATHLETE, {"id": "w1", "sport": "run"}, {}))
    assert out is None
    llm.assert_not_called()
