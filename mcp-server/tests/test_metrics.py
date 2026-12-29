"""astraphe_mcp/metrics.py: the HTTP middleware, call_handler's tool-call outcomes, the
separate /metrics server, and that the MCP ASGI app itself never serves /metrics.

Counters live in prometheus_client's process-global REGISTRY, so every assertion is a
before/after delta rather than an absolute value.
"""
from __future__ import annotations

import errno
import socket

import httpx
import pytest
from prometheus_client import REGISTRY

from astraphe_mcp import metrics
from astraphe_mcp.config import Settings, settings
from astraphe_mcp.metrics import HTTPMetricsMiddleware, start_metrics_server
from astraphe_mcp.tools._call import call_handler


def _value(name: str, **labels) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def _tool_calls(tool: str, outcome: str) -> float:
    return _value("astraphe_mcp_tool_calls_total", tool=tool, outcome=outcome)


def _tool_duration_count(tool: str) -> float:
    return _value("astraphe_mcp_tool_call_duration_seconds_count", tool=tool)


def _http_requests(method: str, status: str) -> float:
    return _value("astraphe_mcp_http_requests_total", method=method, status=status)


def _http_duration_count(method: str) -> float:
    return _value("astraphe_mcp_http_request_duration_seconds_count", method=method)


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


# --- HTTP middleware ---


async def _ok_app(scope, receive, send):
    await send({"type": "http.response.start", "status": 202, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


async def test_middleware_counts_requests_by_method_and_status():
    before = _http_requests("POST", "202")
    before_count = _http_duration_count("POST")

    async with _client(HTTPMetricsMiddleware(_ok_app)) as client:
        assert (await client.post("/mcp")).status_code == 202
        assert (await client.post("/mcp")).status_code == 202

    assert _http_requests("POST", "202") - before == 2
    assert _http_duration_count("POST") - before_count == 2


async def test_middleware_times_until_a_streamed_response_completes():
    async def streaming_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        for _ in range(3):
            await send({"type": "http.response.body", "body": b"data: x\n\n", "more_body": True})
        await send({"type": "http.response.body", "body": b""})

    before_sum = _value("astraphe_mcp_http_request_duration_seconds_sum", method="GET")
    before = _http_requests("GET", "200")

    async with _client(HTTPMetricsMiddleware(streaming_app)) as client:
        response = await client.get("/mcp")
        assert response.content == b"data: x\n\n" * 3

    assert _http_requests("GET", "200") - before == 1
    assert _value("astraphe_mcp_http_request_duration_seconds_sum", method="GET") >= before_sum


async def test_middleware_counts_unhandled_errors_as_500():
    async def broken_app(scope, receive, send):
        raise RuntimeError("boom")

    before = _http_requests("GET", "500")
    async with _client(HTTPMetricsMiddleware(broken_app)) as client:
        with pytest.raises(RuntimeError):
            await client.get("/mcp")

    assert _http_requests("GET", "500") - before == 1


async def test_middleware_folds_unknown_methods_into_other():
    before = _http_requests("OTHER", "202")
    async with _client(HTTPMetricsMiddleware(_ok_app)) as client:
        await client.request("BREW", "/mcp")

    assert _http_requests("OTHER", "202") - before == 1


async def test_middleware_passes_non_http_scopes_through_untouched():
    seen = []

    async def lifespan_app(scope, receive, send):
        seen.append(scope["type"])

    await HTTPMetricsMiddleware(lifespan_app)({"type": "lifespan"}, None, None)
    assert seen == ["lifespan"]


async def test_deployed_app_counts_per_ip_429s(monkeypatch):
    """The real asgi.app (edge -> metrics -> limiter): the metrics middleware wraps BearerIPRateLimit, so its 429s
    (which never reach the MCP app) are still counted."""
    from astraphe_mcp import asgi

    async def deny(*_args, **_kwargs):
        return False

    monkeypatch.setattr(asgi.app.app.app._rate_limiter(), "check", deny)
    before = _http_requests("POST", "429")

    async with _client(asgi.app) as client:
        response = await client.post("/mcp", headers={"Authorization": "Bearer junk"})

    assert response.status_code == 429
    assert _http_requests("POST", "429") - before == 1


# --- /metrics is never on the MCP app ---


def test_asgi_app_is_wrapped_by_metrics_middleware_and_has_no_metrics_route():
    from astraphe_mcp.asgi import _mcp_app, app
    from astraphe_mcp.edge import EdgeHeaderMiddleware

    assert isinstance(app, EdgeHeaderMiddleware)  # outermost: strips the edge secret first
    assert isinstance(app.app, HTTPMetricsMiddleware)
    paths = {getattr(route, "path", None) for route in _mcp_app.routes}
    assert "/metrics" not in paths
    assert not any(str(p).startswith("/metrics") for p in paths if p)


async def test_asgi_app_does_not_serve_metrics():
    from astraphe_mcp.asgi import app

    async with _client(app) as client:
        response = await client.get("/metrics", headers={"Host": "127.0.0.1:8090"})

    assert response.status_code == 404
    assert b"astraphe_mcp_" not in response.content


# --- Tool-call outcomes ---


async def test_tool_call_success(fake_authenticated_call):
    before = _tool_calls("get_athlete_zones", "success")
    before_count = _tool_duration_count("get_athlete_zones")

    await call_handler("get_athlete_zones", {})

    assert _tool_calls("get_athlete_zones", "success") - before == 1
    assert _tool_duration_count("get_athlete_zones") - before_count == 1


async def test_tool_call_unauthenticated(monkeypatch):
    from mcp.server.mcpserver.exceptions import ToolError

    monkeypatch.setattr("astraphe_mcp.tools._call.get_access_token", lambda: None)
    before = _tool_calls("list_workouts", "unauthenticated")
    before_count = _tool_duration_count("list_workouts")

    with pytest.raises(ToolError, match="Not authenticated"):
        await call_handler("list_workouts", {})

    assert _tool_calls("list_workouts", "unauthenticated") - before == 1
    assert _tool_duration_count("list_workouts") - before_count == 1


async def test_tool_call_not_found_when_athlete_profile_missing(fake_authenticated_call):
    from mcp.server.mcpserver.exceptions import ToolError

    fake_authenticated_call._table_seeds["athletes"] = []
    before = _tool_calls("list_workouts", "not_found")

    with pytest.raises(ToolError, match="athlete profile"):
        await call_handler("list_workouts", {})

    assert _tool_calls("list_workouts", "not_found") - before == 1


async def test_tool_call_rate_limited(fake_authenticated_call, monkeypatch):
    from mcp.server.mcpserver.exceptions import ToolError

    monkeypatch.setattr(settings, "MCP_RATE_LIMIT_RPM", 1)
    before_ok = _tool_calls("get_athlete_zones", "success")
    before_limited = _tool_calls("get_athlete_zones", "rate_limited")

    await call_handler("get_athlete_zones", {})
    with pytest.raises(ToolError, match="Rate limit exceeded"):
        await call_handler("get_athlete_zones", {})

    assert _tool_calls("get_athlete_zones", "success") - before_ok == 1
    assert _tool_calls("get_athlete_zones", "rate_limited") - before_limited == 1


async def test_tool_call_error_when_handler_raises(fake_authenticated_call, monkeypatch):
    from mcp.server.mcpserver.exceptions import ToolError

    def broken_handler(args, athlete_id, db):
        raise RuntimeError("boom")

    monkeypatch.setitem(
        __import__("app.services.coach_tools", fromlist=["TOOL_HANDLERS"]).TOOL_HANDLERS,
        "list_workouts",
        broken_handler,
    )
    before = _tool_calls("list_workouts", "error")

    with pytest.raises(ToolError, match="list_workouts failed: internal error"):
        await call_handler("list_workouts", {})

    assert _tool_calls("list_workouts", "error") - before == 1


async def test_tool_call_error_on_unexpected_exception(monkeypatch, fake_authenticated_call):
    """Anything that escapes without a classified ToolError still counts, as error."""

    def explode(_token):
        raise ConnectionError("supabase down")

    monkeypatch.setattr("astraphe_mcp.tools._call.get_scoped_db", explode)
    before = _tool_calls("list_workouts", "error")

    with pytest.raises(ConnectionError):
        await call_handler("list_workouts", {})

    assert _tool_calls("list_workouts", "error") - before == 1


async def test_tool_label_is_the_registered_tool_name(mcp_server, fake_authenticated_call, monkeypatch):
    """Through the real MCP server: the label is the name the tool is registered under."""
    monkeypatch.setitem(
        __import__("app.services.coach_tools", fromlist=["TOOL_HANDLERS"]).TOOL_HANDLERS,
        "list_memories",
        lambda args, athlete_id, db: {"ok": True},
    )
    before = _tool_calls("list_memories", "success")

    result = await mcp_server.call_tool("list_memories", {})

    assert result.is_error is not True
    assert _tool_calls("list_memories", "success") - before == 1


@pytest.fixture
def mcp_server():
    from astraphe_mcp.server import build_mcp_server

    return build_mcp_server()


# --- Metrics server / config ---


@pytest.fixture
def reset_metrics_server(monkeypatch):
    monkeypatch.setattr(metrics, "_server_port", None)


def test_metrics_port_defaults_off_in_development():
    assert Settings(_env_file=None, APP_ENV="development").METRICS_PORT == 0
    assert Settings(_env_file=None, APP_ENV="production").METRICS_PORT == 9464
    assert Settings(_env_file=None, APP_ENV="development", METRICS_PORT=9999).METRICS_PORT == 9999
    assert Settings(_env_file=None, APP_ENV="production", METRICS_PORT=0).METRICS_PORT == 0


def test_metrics_server_disabled_when_port_is_zero(reset_metrics_server, monkeypatch):
    calls = []
    monkeypatch.setattr(metrics, "start_http_server", lambda port: calls.append(port))

    assert start_metrics_server(0) is False
    monkeypatch.setattr(settings, "METRICS_PORT", 0)
    assert start_metrics_server() is False
    assert calls == []


def test_metrics_server_starts_once(reset_metrics_server, monkeypatch):
    calls = []
    monkeypatch.setattr(metrics, "start_http_server", lambda port: calls.append(port))
    monkeypatch.setattr(settings, "METRICS_PORT", 9464)

    assert start_metrics_server() is True
    assert start_metrics_server() is True
    assert start_metrics_server(9999) is True
    assert calls == [9464]


def test_metrics_server_port_in_use_logs_warning_and_does_not_raise(reset_metrics_server, monkeypatch, caplog):
    # Simulated rather than a real second bind: http.server sets SO_REUSEADDR, which on
    # Windows lets a second bind to a busy port succeed, so a real collision isn't portable.
    def busy(port):
        raise OSError(errno.EADDRINUSE, "Address already in use")

    monkeypatch.setattr(metrics, "start_http_server", busy)
    with caplog.at_level("WARNING", logger="astraphe_mcp.metrics"):
        assert start_metrics_server(9464) is False

    assert metrics._server_port is None
    assert any("metrics server not started" in r.getMessage() for r in caplog.records)


def test_metrics_server_serves_metrics_on_its_own_port(reset_metrics_server):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    assert start_metrics_server(port) is True
    response = httpx.get(f"http://127.0.0.1:{port}/metrics", timeout=5)
    assert response.status_code == 200
    assert "astraphe_mcp_tool_calls_total" in response.text
