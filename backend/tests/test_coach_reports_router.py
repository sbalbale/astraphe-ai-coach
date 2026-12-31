"""POST /v1/coach/messages/{id}/report ("Report this reply", App Store 1.2 / 4.7)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from app.dependencies import get_current_athlete, get_user_db
from app.main import app

ATHLETE = "550e8400-e29b-41d4-a716-446655440000"
OTHER = "11111111-2222-3333-4444-555555555555"
MSG = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


class _Query:
    def __init__(self, db: "_Db", table: str):
        self.db = db
        self.table = table
        self.filters: dict = {}

    def select(self, *_a, **_k):
        return self

    def eq(self, col, val):
        self.filters[col] = val
        return self

    def limit(self, *_a, **_k):
        return self

    def insert(self, payload, **kwargs):
        self.db.inserts.append((self.table, payload, kwargs))
        return self

    def execute(self):
        if self.db.fail_on == self.table:
            raise RuntimeError("db down")
        if self.table == "coach_messages":
            # Mimics RLS + the athlete filter: only the caller's rows come back.
            rows = [
                m for m in self.db.messages
                if all(m.get(k) == v for k, v in self.filters.items())
            ]
            return MagicMock(data=rows)
        return MagicMock(data=[])


class _Db:
    def __init__(self, messages=None, fail_on=None):
        self.messages = messages or []
        self.inserts: list = []
        self.fail_on = fail_on

    def table(self, name):
        assert name in ("coach_messages", "coach_message_reports")
        return _Query(self, name)


@pytest.fixture
def make_client():
    def _make(db, athlete=ATHLETE):
        app.dependency_overrides[get_current_athlete] = lambda: athlete
        app.dependency_overrides[get_user_db] = lambda: db
        return TestClient(app)

    yield _make
    app.dependency_overrides = {}


def _url(mid=MSG):
    return f"/v1/coach/messages/{mid}/report"


def _ai_msg(**kw):
    return {"id": MSG, "athlete_id": ATHLETE, "role": "ai", **kw}


def test_requires_auth():
    app.dependency_overrides = {}
    with TestClient(app) as c:
        res = c.post(_url(), json={"reason": "unsafe"})
    assert res.status_code in (401, 403)


def test_reports_own_ai_message(make_client):
    db = _Db([_ai_msg()])
    with make_client(db) as c:
        res = c.post(_url(), json={"reason": "unsafe", "note": "  told me to run on a fracture  "})
    assert res.status_code == 201
    assert res.json() == {"status": "success"}
    [(table, payload, kwargs)] = db.inserts
    assert table == "coach_message_reports"
    assert payload == {
        "athlete_id": ATHLETE,
        "message_id": MSG,
        "reason": "unsafe",
        "note": "told me to run on a fracture",
    }
    assert kwargs == {}


def test_second_report_on_same_reply_is_kept(make_client):
    db = _Db([_ai_msg()])
    with make_client(db) as c:
        a = c.post(_url(), json={"reason": "inaccurate"})
        b = c.post(_url(), json={"reason": "unsafe", "note": "ignored my injury"})
    assert (a.status_code, b.status_code) == (201, 201)
    assert [p["reason"] for _, p, _ in db.inserts] == ["inaccurate", "unsafe"]
    assert db.inserts[1][1]["note"] == "ignored my injury"


def test_blank_note_stored_as_null(make_client):
    db = _Db([_ai_msg()])
    with make_client(db) as c:
        res = c.post(_url(), json={"reason": "other", "note": "   "})
    assert res.status_code == 201
    assert db.inserts[0][1]["note"] is None


@pytest.mark.parametrize("body", [
    {},
    {"reason": "boring"},
    {"reason": "unsafe", "note": "x" * 501},
])
def test_validation(make_client, body):
    db = _Db([_ai_msg()])
    with make_client(db) as c:
        res = c.post(_url(), json=body)
    assert res.status_code == 422
    assert db.inserts == []


def test_non_uuid_message_id_is_422(make_client):
    with make_client(_Db()) as c:
        res = c.post(_url("not-a-uuid"), json={"reason": "unsafe"})
    assert res.status_code == 422


def test_someone_elses_message_is_404(make_client):
    db = _Db([{"id": MSG, "athlete_id": OTHER, "role": "ai"}])
    with make_client(db) as c:
        res = c.post(_url(), json={"reason": "offensive"})
    assert res.status_code == 404
    assert db.inserts == []


def test_own_user_message_is_404(make_client):
    db = _Db([_ai_msg(role="user")])
    with make_client(db) as c:
        res = c.post(_url(), json={"reason": "inaccurate"})
    assert res.status_code == 404
    assert db.inserts == []


def test_missing_message_is_404(make_client):
    with make_client(_Db()) as c:
        res = c.post(_url(), json={"reason": "inaccurate"})
    assert res.status_code == 404


def test_db_failure_is_503(make_client):
    db = _Db([_ai_msg()], fail_on="coach_message_reports")
    with make_client(db) as c:
        res = c.post(_url(), json={"reason": "unsafe"})
    assert res.status_code == 503


def test_rate_limited(make_client):
    db = _Db([_ai_msg()])
    with make_client(db) as c:
        codes = [c.post(_url(), json={"reason": "other"}).status_code for _ in range(21)]
    assert codes[:20] == [201] * 20
    assert codes[20] == 429
