"""Shared provider HTTP clients (app.core.http_clients) and the batched Strava backfill lookup."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.core import http_clients
from app.services import strava, whoop


@pytest.fixture(autouse=True)
def _clean_clients():
    http_clients._clients.clear()
    http_clients._closers.clear()
    yield
    http_clients._clients.clear()
    http_clients._closers.clear()


class _CountingFactory:
    """Stands in for httpx.AsyncClient inside http_clients, routing to a MockTransport."""

    def __init__(self, handler):
        self.created = 0
        self._real = httpx.AsyncClient
        self._transport = httpx.MockTransport(handler)

    def __call__(self, **kwargs):
        self.created += 1
        return self._real(transport=self._transport, **kwargs)


def test_same_loop_reuses_client_and_new_loop_gets_its_own():
    async def two():
        return http_clients.get_shared_async_client("strava"), http_clients.get_shared_async_client("strava")

    a1, a2 = asyncio.run(two())
    assert a1 is a2
    b1, _ = asyncio.run(two())
    assert b1 is not a1  # a different loop never reuses a client bound to another loop


def test_providers_get_separate_clients():
    async def go():
        return whoop._http_client(), strava._http_client()

    w, s = asyncio.run(go())
    assert w is not s


def test_closed_client_is_replaced_and_aclose_closes_loop_clients():
    async def go():
        c1 = http_clients.get_shared_async_client("whoop")
        await asyncio.sleep(0)  # park the loop's closer, as a real request would
        await http_clients.aclose_shared_clients()
        assert c1.is_closed
        c2 = http_clients.get_shared_async_client("whoop")
        assert c2 is not c1 and not c2.is_closed
        # Regression: the first closer, once dropped, must not run later on this
        # still-live loop and close the replacement client mid-flight.
        for _ in range(5):
            await asyncio.sleep(0)
        assert not c2.is_closed
        assert http_clients.get_shared_async_client("whoop") is c2
        await http_clients.aclose_shared_clients()

    asyncio.run(go())
    assert http_clients._clients == {}


def test_strava_calls_reuse_one_client_and_keep_per_call_timeout_and_headers():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": 1}, headers={"Set-Cookie": "sid=abc; Path=/"})

    factory = _CountingFactory(handler)

    async def go():
        await strava.get_activity(1, "tok-a")
        await strava.get_activity(2, "tok-b")
        await strava.get_activity_streams(3, "tok-c")
        await http_clients.aclose_shared_clients()

    with patch.object(http_clients.httpx, "AsyncClient", factory):
        asyncio.run(go())

    assert factory.created == 1
    assert [r.headers["Authorization"] for r in seen] == ["Bearer tok-a", "Bearer tok-b", "Bearer tok-c"]
    assert seen[0].extensions["timeout"]["read"] == 30.0
    assert seen[2].extensions["timeout"]["read"] == 60.0
    # Cookies set by one response never ride along on the next user's request.
    assert all("cookie" not in r.headers for r in seen)


def test_whoop_calls_reuse_one_client():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    factory = _CountingFactory(handler)

    async def go():
        await whoop.fetch_profile("tok")
        await whoop.fetch_body_measurement("tok")
        await whoop.fetch_sleep_data("tok", "s1")
        await http_clients.aclose_shared_clients()

    with patch.object(http_clients.httpx, "AsyncClient", factory):
        asyncio.run(go())
    assert factory.created == 1


# ---------------------------------------------------------------------------
# Batched backfill existence lookup
# ---------------------------------------------------------------------------


def _lookup_db(existing_ids):
    db = MagicMock()
    calls = []

    def in_(col, ids):
        calls.append(list(ids))
        chain = MagicMock()
        chain.eq.return_value.execute.return_value = SimpleNamespace(
            data=[{"strava_activity_id": i} for i in ids if i in existing_ids]
        )
        return chain

    db.table.return_value.select.return_value.eq.return_value.in_.side_effect = in_
    return db, calls


def test_lookup_chunks_and_returns_string_ids():
    db, calls = _lookup_db(existing_ids={5, 250})
    found = asyncio.run(strava._strava_ids_with_streams_fetched(db, "ath", list(range(1, 301)) + [5]))
    assert found == {"5", "250"}
    assert [len(c) for c in calls] == [200, 100]  # deduped, chunked under URL limits


def test_lookup_empty_makes_no_query():
    db, calls = _lookup_db(existing_ids=set())
    assert asyncio.run(strava._strava_ids_with_streams_fetched(db, "ath", [])) == set()
    assert calls == []


class _ListClient:
    def __init__(self, pages):
        self._pages = pages

    async def get(self, *_a, **_k):
        return self._pages.pop(0) if self._pages else SimpleNamespace(status_code=200, json=lambda: [], headers={})


def test_backfill_page_does_one_lookup_and_skips_fetched():
    recent = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    activities = [{"id": i, "start_date": recent} for i in range(1, 51)]
    page = SimpleNamespace(status_code=200, json=lambda: activities, headers={})
    db, calls = _lookup_db(existing_ids=set(range(1, 41)))
    client = _ListClient([page])

    with patch.object(strava, "_http_client", lambda: client), patch.object(
        strava, "ingest_strava_activity", AsyncMock()
    ) as mock_ingest, patch.object(strava, "_finalize_strava_sync", AsyncMock()), patch.object(
        strava, "get_valid_token", AsyncMock(return_value="tok")
    ), patch.object(strava.asyncio, "sleep", AsyncMock()):
        total = asyncio.run(strava.backfill_historical_data("ath", 999, "tok", db, days=30))

    assert len(calls) == 1  # one existence query for the whole page, not 50
    assert total == 10
    assert sorted(c.kwargs["activity_id"] for c in mock_ingest.await_args_list) == list(range(41, 51))


def test_whoop_collection_survives_aclose_during_429_sleep():
    """A long rate-limit sleep may outlive the shared client (shutdown / aclose);
    the next page request must use a live client, not the closed one."""
    responses = [
        httpx.Response(429, headers={"Retry-After": "1"}),
        httpx.Response(200, json={"records": [{"id": 1}]}),
    ]
    factory = _CountingFactory(lambda req: responses.pop(0))
    real_sleep = asyncio.sleep

    async def sleep_and_close(_s):
        await http_clients.aclose_shared_clients()
        await real_sleep(0)

    async def go():
        with patch.object(whoop.asyncio, "sleep", sleep_and_close):
            return await whoop.fetch_collection("tok", "recovery")

    with patch.object(http_clients.httpx, "AsyncClient", factory):
        records = asyncio.run(go())
    assert [r["id"] for r in records] == [1]
    assert factory.created == 2


def test_asyncio_run_closes_its_clients_at_loop_shutdown():
    """Worker threads use asyncio.run per call; their clients must not outlive the loop."""
    holder = {}

    async def go():
        holder["c"] = http_clients.get_shared_async_client("strava")
        await asyncio.sleep(0)

    asyncio.run(go())
    assert holder["c"].is_closed
    assert http_clients._clients == {}
    assert http_clients._closers == {}


def test_backfill_rechecks_skip_list_after_rate_limit_sleep():
    recent = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    activities = [{"id": i, "start_date": recent} for i in (1, 2, 3)]
    page = SimpleNamespace(status_code=200, json=lambda: activities, headers={})
    existing: set = set()
    db, calls = _lookup_db(existing_ids=existing)
    client = _ListClient([page])
    attempts = {"n": 0}

    async def ingest(**kw):
        if kw["activity_id"] == 1 and attempts["n"] == 0:
            attempts["n"] += 1
            existing.add(2)  # a webhook ingests activity 2 while we sleep
            raise strava.StravaRateLimitError(retry_after=5)

    with patch.object(strava, "_http_client", lambda: client), patch.object(
        strava, "ingest_strava_activity", AsyncMock(side_effect=ingest)
    ) as mock_ingest, patch.object(strava, "_finalize_strava_sync", AsyncMock()), patch.object(
        strava, "get_valid_token", AsyncMock(return_value="tok")
    ), patch.object(strava.asyncio, "sleep", AsyncMock()):
        asyncio.run(strava.backfill_historical_data("ath", 999, "tok", db, days=30))

    ingested = [c.kwargs["activity_id"] for c in mock_ingest.await_args_list]
    assert ingested == [1, 1, 3]  # 2 was skipped after the re-check
    assert calls == [[1, 2, 3], [2, 3]]


@pytest.fixture(autouse=True)
def _strava_enabled(monkeypatch):
    """The Strava backfill tests exercise the integration itself (off by default)."""
    from app.config import settings as _settings

    monkeypatch.setattr(_settings, "STRAVA_ENABLED", True)
