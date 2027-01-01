"""Structured logging: JSON shape, context, redaction, request IDs, 500s, client log."""

import asyncio
import json
import logging

import pytest
from fastapi import APIRouter

from app.core import log_config
from app.core.log_config import JsonFormatter, ContextFilter, TextFormatter, bind, context_with, log_context
from app.main import app
from app.routers import client_log


def _record(msg="hello %s", args=("world",), level=logging.INFO, exc_info=None, **extra):
    record = logging.LogRecord("app.test", level, __file__, 1, msg, args, exc_info)
    for k, v in extra.items():
        setattr(record, k, v)
    ContextFilter().filter(record)
    return record


def _json(record):
    return json.loads(JsonFormatter().format(record))


def test_json_has_core_fields_and_extras():
    out = _json(_record(activity_id=42))
    assert out["level"] == "INFO"
    assert out["logger"] == "app.test"
    assert out["msg"] == "hello world"
    assert out["activity_id"] == 42
    assert out["ts"].endswith("+00:00")


def test_context_fields_land_on_every_record_and_nest():
    with log_context(request_id="req-1", job="poll"):
        with log_context(athlete_id="ath-1"):
            out = _json(_record())
        assert "athlete_id" not in _json(_record())
    assert out["request_id"] == "req-1"
    assert out["job"] == "poll"
    assert out["athlete_id"] == "ath-1"
    assert "request_id" not in _json(_record())


def test_bind_mutates_the_shared_request_dict():
    with log_context(request_id="r") as ctx:
        bind(athlete_id="a1", ignored=None)
        assert ctx == {"request_id": "r", "athlete_id": "a1"}


def test_context_with_builds_a_task_context():
    async def main():
        with log_context(request_id="r"):
            ctx = context_with(job="sync")

        async def inner():
            return log_config.get_context()

        return await asyncio.create_task(inner(), context=ctx)

    assert asyncio.run(main()) == {"request_id": "r", "job": "sync"}


def test_exceptions_include_traceback_and_type():
    try:
        raise ValueError("bad")
    except ValueError:
        import sys

        out = _json(_record(exc_info=sys.exc_info()))
    assert out["exc_type"] == "ValueError"
    assert "Traceback" in out["exc"]


def test_secrets_are_redacted_by_key_and_in_text():
    out = _json(
        _record(
            "token exchange failed: %s",
            ("refresh_token=abc123def456 Authorization: Bearer abcdefghijklmnop",),
            access_token="tok",
            payload={"client_secret": "s", "ok": 1},
        )
    )
    assert out["access_token"] == "[redacted]"
    assert out["payload"] == {"client_secret": "[redacted]", "ok": 1}
    assert "abc123def456" not in out["msg"]
    assert "abcdefghijklmnop" not in out["msg"]
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
    assert jwt not in _json(_record("token %s", (jwt,)))["msg"]


def test_bad_format_args_never_raise():
    out = _json(_record("needs two %s %s", ("one",)))
    assert "needs two" in out["msg"]


def test_text_formatter_is_readable():
    line = TextFormatter().format(_record(activity_id=7))
    assert "INFO" in line and "hello world" in line and "activity_id=7" in line


def test_configure_logging_installs_one_handler(monkeypatch):
    root = logging.getLogger()
    before = list(root.handlers)
    try:
        log_config.configure_logging(level="DEBUG", fmt="json")
        log_config.configure_logging(level="INFO", fmt="json")
        ours = [h for h in root.handlers if getattr(h, "_astraphe", False)]
        assert len(ours) == 1
        assert isinstance(ours[0].formatter, JsonFormatter)
        assert logging.getLogger("uvicorn.access").disabled
    finally:
        for h in list(root.handlers):
            if getattr(h, "_astraphe", False):
                root.removeHandler(h)
        for h in before:
            if h not in root.handlers:
                root.addHandler(h)


# --- Request middleware ------------------------------------------------------

_boom = APIRouter()


@_boom.get("/__test__/boom/{item}")
async def _boom_route(item: str):
    bind(athlete_id="ath-boom")
    raise RuntimeError("kaboom")


app.include_router(_boom)


def test_request_id_is_generated_and_echoed(client):
    res = client.get("/health")
    assert len(res.headers["x-request-id"]) == 32


def test_valid_incoming_request_id_is_kept_and_invalid_replaced(client):
    assert client.get("/health", headers={"X-Request-ID": "abc-123-def"}).headers["x-request-id"] == "abc-123-def"
    assert client.get("/health", headers={"X-Request-ID": "bad id!"}).headers["x-request-id"] != "bad id!"


def test_unhandled_exception_returns_request_id_and_logs_traceback(client, caplog):
    from fastapi.testclient import TestClient

    with caplog.at_level(logging.INFO):
        res = TestClient(app, raise_server_exceptions=False).get("/__test__/boom/x")
    assert res.status_code == 500
    body = res.json()
    assert body["detail"] == "Internal error"
    assert body["request_id"] == res.headers["x-request-id"]

    err = next(r for r in caplog.records if r.name == "app.errors")
    assert err.exc_info and err.exc_info[0] is RuntimeError
    assert err.request_id == body["request_id"]
    assert err.athlete_id == "ath-boom"
    assert err.route == "/__test__/boom/{item}"

    access = next(r for r in caplog.records if r.name == "app.access")
    assert access.levelno == logging.ERROR
    assert access.status == 500
    assert access.route == "/__test__/boom/{item}"


def test_access_line_has_route_status_and_duration(client, caplog):
    with caplog.at_level(logging.DEBUG, logger="app.access"):
        client.get("/health")
    rec = next(r for r in caplog.records if r.name == "app.access")
    assert rec.status == 200 and rec.method == "GET" and rec.route == "/health"
    assert rec.levelno == logging.DEBUG  # health checks stay out of INFO
    assert isinstance(rec.duration_ms, float)


# --- /v1/client-log ----------------------------------------------------------


@pytest.fixture
def allow_client_log(monkeypatch):
    calls = []

    async def check(key, limit, window, cost=1):
        if key.startswith("client-log-bytes:"):
            return True  # the byte budget has its own test
        calls.append(key)
        return len(calls) <= 2

    monkeypatch.setattr(client_log._limiter, "check", check)
    return calls


def test_client_log_writes_entries_to_client_logger(client, caplog, allow_client_log):
    with caplog.at_level(logging.INFO, logger="client"):
        res = client.post(
            "/v1/client-log",
            json={
                "app_version": "2.0.0",
                "entries": [{"message": "TypeError: x is undefined", "source": "window.error", "request_id": "r1"}],
            },
        )
    assert res.status_code == 204
    rec = next(r for r in caplog.records if r.name == "client")
    assert rec.getMessage() == "TypeError: x is undefined"
    assert rec.levelno == logging.WARNING
    assert rec.client_request_id == "r1" and rec.app_version == "2.0.0"


def test_client_log_scrubs_email_addresses(client, caplog, allow_client_log):
    with caplog.at_level(logging.INFO, logger="client"):
        res = client.post(
            "/v1/client-log",
            json={
                "user_agent": "Mozilla/5.0",
                "entries": [{
                    "message": "AuthApiError: User already registered: jane.doe+tri@Example.co.uk",
                    "stack": "signUp@https://app.astrapheai.com/_app/x.js:1:2\nGET /v1/x?email=jane%40gmail.com",
                    "source": "signup",
                    "route": "/auth/signup",
                }],
            },
        )
    assert res.status_code == 204
    rec = next(r for r in caplog.records if r.name == "client")
    assert rec.getMessage() == "AuthApiError: User already registered: [email]"
    # Stack frames (fn@https://host/...) survive; the encoded address doesn't.
    assert rec.client_stack == "signUp@https://app.astrapheai.com/_app/x.js:1:2\nGET /v1/x?email=[email]"
    assert "jane" not in caplog.text


def test_client_log_rejects_oversized_batches(client, allow_client_log):
    entries = [{"message": "e"}] * (client_log.MAX_ENTRIES + 1)
    assert client.post("/v1/client-log", json={"entries": entries}).status_code == 422
    assert client.post("/v1/client-log", json={"entries": [{"message": "x" * 5000}]}).status_code == 422


def test_client_log_clips_long_fields(client, caplog, allow_client_log):
    with caplog.at_level(logging.INFO, logger="client"):
        res = client.post(
            "/v1/client-log",
            json={"entries": [{"message": "m" * 1000, "stack": "s" * 8000}]},
        )
    assert res.status_code == 204
    rec = next(r for r in caplog.records if r.name == "client")
    assert len(rec.getMessage()) == client_log.LOGGED_MESSAGE_CHARS
    assert len(rec.client_stack) == client_log.LOGGED_STACK_CHARS


def test_client_log_per_ip_byte_budget(client, caplog, monkeypatch):
    """Per IP, at most CLIENT_LOG_KB_PER_MINUTE of entries are logged a minute: a batch
    past the budget is cut to fit, and once it's used up further batches get 429."""
    from app.core.rate_limiter import RateLimiter

    monkeypatch.setattr(client_log, "_limiter", RateLimiter())
    monkeypatch.setattr("app.core.redis.get_redis", lambda: None)
    monkeypatch.setattr(client_log, "CLIENT_LOG_KB_PER_MINUTE", 16)
    entry = {"message": "m" * 1000, "stack": "s" * 8000}  # clipped to 500 + 2000 chars
    body = {"entries": [entry] * client_log.MAX_ENTRIES}  # ~50 KB after clipping
    with caplog.at_level(logging.INFO, logger="client"):
        first = client.post("/v1/client-log", json=body)
        second = client.post("/v1/client-log", json=body)
    assert first.status_code == 204
    assert second.status_code == 429
    logged = [r for r in caplog.records if r.name == "client"]
    assert 0 < len(logged) < client_log.MAX_ENTRIES
    assert sum(len(r.getMessage()) + len(r.client_stack) for r in logged) <= 16 * 1024


def test_client_log_is_rate_limited(client, allow_client_log):
    body = {"entries": [{"message": "e"}]}
    assert [client.post("/v1/client-log", json=body).status_code for _ in range(3)] == [204, 204, 429]
