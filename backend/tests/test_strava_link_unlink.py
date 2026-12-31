"""Strava webhook owner lookup, link ordering and unlink (grant revoke + strava_athlete_id)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import BackgroundTasks
from fastapi.testclient import TestClient

from app.dependencies import get_admin_db, get_current_athlete
from app.main import app
from app.routers import sync as sync_router


class _Q:
    def __init__(self, db, name):
        self.db, self.name, self.op, self.payload, self.filters = db, name, "select", None, []

    def select(self, *_a, **_k):
        return self

    def eq(self, col, val):
        self.filters.append((col, val))
        return self

    def maybe_single(self):
        self.single = True
        return self

    def update(self, payload):
        self.op, self.payload = "update", payload
        return self

    def upsert(self, payload, **_k):
        self.op, self.payload = "upsert", payload
        return self

    def delete(self):
        self.op = "delete"
        return self

    def execute(self):
        self.db.log.append((self.name, self.op, self.payload))
        fail = self.db.fail.get((self.name, self.op))
        if fail:
            raise fail
        if self.op == "select":
            if getattr(self, "single", False):
                return None if self.db.single_none else SimpleNamespace(data=self.db.rows.get(self.name))
            return SimpleNamespace(data=self.db.lists.get(self.name, []))
        return SimpleNamespace(data=[{}])


class _Db:
    def __init__(self, rows=None, lists=None, fail=None, single_none=False):
        self.rows, self.lists, self.fail, self.single_none = rows or {}, lists or {}, fail or {}, single_none
        self.log: list = []

    def table(self, name):
        return _Q(self, name)


def test_webhook_unknown_owner_is_200_when_maybe_single_returns_none(monkeypatch):
    """postgrest's maybe_single() returns None for no row: .data on it was a 500 that Strava retried."""
    monkeypatch.setattr(sync_router.settings, "STRAVA_WEBHOOK_SUBSCRIPTION_ID", 4242)
    app.dependency_overrides[get_admin_db] = lambda: _Db(single_none=True)
    try:
        with TestClient(app) as client:
            res = client.post(
                "/v1/sync/strava/webhook",
                json={"subscription_id": 4242, "aspect_type": "create", "object_type": "activity",
                      "object_id": 1, "owner_id": 999},
            )
    finally:
        app.dependency_overrides = {}
    assert res.status_code == 200


def _link(db, data):
    with patch.object(sync_router, "invalidate_athlete_caches", AsyncMock()):
        asyncio.run(sync_router._link_strava("ath-1", data, db, BackgroundTasks()))


def test_link_updates_the_athlete_before_saving_the_token():
    db = _Db(rows={"athletes": {"strava_athlete_id": None}})
    _link(db, {"access_token": "t", "strava_athlete_id": 777})
    writes = [(n, op) for n, op, _ in db.log if op != "select"]
    assert writes == [("athletes", "update"), ("oauth_tokens", "upsert")]


def test_link_refused_by_athletes_unique_saves_no_token():
    db = _Db(
        rows={"athletes": {"strava_athlete_id": None}},
        fail={("athletes", "update"): RuntimeError("duplicate key value (23505)")},
    )
    with pytest.raises(RuntimeError):
        _link(db, {"access_token": "t", "strava_athlete_id": 777})
    assert not any(n == "oauth_tokens" for n, _, _ in db.log)  # no half-linked token row


def test_link_token_failure_restores_the_previous_strava_id():
    db = _Db(
        rows={"athletes": {"strava_athlete_id": 555}},
        fail={("oauth_tokens", "upsert"): RuntimeError("duplicate key value (23505)")},
    )
    with pytest.raises(RuntimeError):
        _link(db, {"access_token": "t", "strava_athlete_id": 777})
    updates = [p for n, op, p in db.log if n == "athletes" and op == "update"]
    assert updates == [{"strava_athlete_id": 777}, {"strava_athlete_id": 555}]


def _no_purge():
    """The data purge on unlink is covered in test_strava_disable_purge.py."""
    from contextlib import ExitStack

    from app.services import strava_purge

    stack = ExitStack()
    stack.enter_context(
        patch.object(strava_purge, "purge_strava_for_athlete", return_value=strava_purge.PurgeReport())
    )
    stack.enter_context(patch.object(strava_purge, "recompute_after_purge"))
    return stack


def test_unlink_strava_revokes_the_grant_and_clears_strava_athlete_id():
    db = _Db(lists={"oauth_tokens": [{"provider": "strava", "access_token": "tok"}]})
    db.lists_after_delete = []
    app.dependency_overrides[get_current_athlete] = lambda: "ath-1"
    app.dependency_overrides[get_admin_db] = lambda: db
    posted = MagicMock(return_value=SimpleNamespace(status_code=200))

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, data=None):
            return posted(url, data)

    try:
        # The token is refreshed first when expired (get_valid_token).
        with patch("httpx.AsyncClient", _Client), patch(
            "app.services.strava.get_valid_token", AsyncMock(return_value="tok")
        ), patch.object(sync_router, "invalidate_athlete_caches", AsyncMock()), _no_purge():
            with TestClient(app) as client:
                db.lists["oauth_tokens"] = [{"provider": "strava", "access_token": "tok"}]
                res = client.delete("/v1/sync/strava")
    finally:
        app.dependency_overrides = {}
    assert res.status_code == 200
    url, data = posted.call_args.args
    assert url.endswith("/oauth/deauthorize") and data == {"access_token": "tok"}
    assert ("athletes", "update", {"strava_athlete_id": None}) in db.log


def test_unlink_strava_still_unlinks_when_revoke_fails():
    db = _Db(lists={"oauth_tokens": []})
    app.dependency_overrides[get_current_athlete] = lambda: "ath-1"
    app.dependency_overrides[get_admin_db] = lambda: db
    try:
        with patch.object(sync_router, "invalidate_athlete_caches", AsyncMock()), _no_purge():
            with TestClient(app) as client:
                res = client.delete("/v1/sync/strava")
    finally:
        app.dependency_overrides = {}
    assert res.status_code == 200
    assert ("oauth_tokens", "delete", None) in db.log


@pytest.fixture(autouse=True)
def _strava_enabled(monkeypatch):
    """These tests cover the integration itself; it is off by default (STRAVA_ENABLED)."""
    from app.config import settings as _settings

    monkeypatch.setattr(_settings, "STRAVA_ENABLED", True)
