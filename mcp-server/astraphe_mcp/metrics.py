"""Prometheus metrics for the MCP server.

/metrics is served by prometheus_client's own HTTP server on settings.METRICS_PORT
(start_metrics_server), never through the MCP ASGI app: the Service only exposes 8090
and the metrics shouldn't be reachable from mcp.astrapheai.com.

Label names avoid job/namespace/pod/app/instance/node: Prometheus scrapes with
honor_labels: true, so those would override the target labels.
"""
from __future__ import annotations

import logging
import time

from prometheus_client import Counter, Histogram, start_http_server

logger = logging.getLogger(__name__)

HTTP_REQUESTS = Counter(
    "astraphe_mcp_http_requests_total",
    "HTTP requests handled by the MCP server, by method and response status.",
    ["method", "status"],
)
HTTP_REQUEST_DURATION = Histogram(
    "astraphe_mcp_http_request_duration_seconds",
    "Time from request start until the response completed (long for streamed responses).",
    ["method"],
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30),
)
TOOL_CALLS = Counter(
    "astraphe_mcp_tool_calls_total",
    "MCP tool calls by tool and outcome (success|error|rate_limited|unauthenticated|not_found|forbidden).",
    ["tool", "outcome"],
)
TOOL_CALL_DURATION = Histogram(
    "astraphe_mcp_tool_call_duration_seconds",
    "MCP tool call duration, all outcomes.",
    ["tool"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30),
)
EDGE_HEADER = Counter(
    "astraphe_mcp_edge_header_total",
    "Requests by Cloudflare edge header check (valid, missing, invalid); only counted while CLOUDFLARE_EDGE_SECRET is set.",
    ["result"],
)
for _result in ("valid", "missing", "invalid"):
    EDGE_HEADER.labels(result=_result)

# Anything else is folded into OTHER so a client can't mint label values.
_KNOWN_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})

_server_port: int | None = None


def start_metrics_server(port: int | None = None) -> bool:
    """Serve /metrics on `port` (default settings.METRICS_PORT; 0 disables).

    Idempotent: later calls are no-ops once a server is up. A port already in use is
    logged and skipped rather than taking the MCP server down with it. Returns whether a
    metrics server is running after the call.
    """
    global _server_port
    if _server_port is not None:
        return True
    if port is None:
        from astraphe_mcp.config import settings

        port = settings.METRICS_PORT or 0
    if port <= 0:
        logger.info("[mcp] metrics server disabled (METRICS_PORT=0)")
        return False
    try:
        start_http_server(port)
    except OSError as e:
        logger.warning("[mcp] metrics server not started on port %s: %s", port, e)
        return False
    _server_port = port
    logger.info("[mcp] metrics server listening on :%s/metrics", port)
    return True


class HTTPMetricsMiddleware:
    """Pure-ASGI request counter/timer. Status comes from http.response.start; the timer
    runs until the wrapped app returns, i.e. the response (including a long-lived
    Streamable HTTP stream) has finished. Non-http scopes (lifespan) pass straight
    through."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        method = scope.get("method", "").upper()
        if method not in _KNOWN_METHODS:
            method = "OTHER"
        status: int | None = None

        async def send_wrapper(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        start = time.perf_counter()
        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            if status is None:
                status = 500  # what the server will answer for an unhandled error
            raise
        finally:
            HTTP_REQUEST_DURATION.labels(method=method).observe(time.perf_counter() - start)
            # No response started and no error (e.g. cancelled on client disconnect).
            HTTP_REQUESTS.labels(method=method, status=str(status) if status is not None else "0").inc()
