"""Per-request logging context, access log and last-resort error handler.

Pure ASGI (not BaseHTTPMiddleware) so the context is set in the same task that runs the
route, and so an unhandled exception can be logged with that context before it's gone.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from typing import Callable

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core import metrics, tracing
from app.core.log_config import log_context, redact_secret_path as _redact_path

logger = logging.getLogger("app.access")
error_logger = logging.getLogger("app.errors")

REQUEST_ID_HEADER = "X-Request-ID"
_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{8,64}$")
# Polled constantly by uptime checks and probes; keep them out of INFO.
_QUIET_PATHS = {"/health"}


def _request_id(scope: Scope) -> str:
    for name, value in scope.get("headers") or ():
        if name == b"x-request-id":
            candidate = value.decode("latin-1").strip()
            if _VALID_REQUEST_ID.match(candidate):
                return candidate
            break
    return uuid.uuid4().hex


def _route_template(scope: Scope) -> str:
    route = scope.get("route")
    path = getattr(route, "path", None)
    return path or _redact_path(scope.get("path", ""))


def _metrics_route(scope: Scope) -> str:
    # Never the raw path: unmatched requests (scanners, typos) would each mint a series.
    return getattr(scope.get("route"), "path", None) or metrics.UNMATCHED_ROUTE


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp, client_ip: Callable[[Request], str] | None = None) -> None:
        self.app = app
        self.client_ip = client_ip

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = _request_id(scope)
        start = time.perf_counter()
        status = {"code": 500, "started": False}

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
                status["started"] = True
                headers = list(message.get("headers") or [])
                headers.append((b"x-request-id", request_id.encode("latin-1")))
                message = {**message, "headers": headers}
            await send(message)

        metrics.HTTP_IN_PROGRESS.inc()
        # Runs inside the FastAPI server span (FastAPIInstrumentor is outermost), so log lines
        # from here on carry its trace_id.
        span_token = tracing.start_request(request_id)
        with log_context(request_id=request_id) as ctx:
            try:
                await self.app(scope, receive, send_wrapper)
            except Exception as exc:
                tracing.record_exception(exc)
                ctx["route"] = _route_template(scope)
                error_logger.exception(
                    "unhandled %s on %s %s", type(exc).__name__, scope.get("method"), ctx["route"]
                )
                if status["started"]:
                    raise
                response = JSONResponse(
                    {"detail": "Internal error", "request_id": request_id},
                    status_code=500,
                )
                await response(scope, receive, send_wrapper)
            finally:
                metrics.HTTP_IN_PROGRESS.dec()
                self._record_metrics(scope, status["code"], start)
                self._access_log(scope, ctx, status["code"], start)
                tracing.end_request(span_token)

    @staticmethod
    def _record_metrics(scope: Scope, code: int, start: float) -> None:
        try:
            metrics.record_http_request(
                str(scope.get("method") or ""), _metrics_route(scope), code, time.perf_counter() - start
            )
        except Exception:  # expected: metrics must never break a response
            error_logger.debug("recording request metrics failed", exc_info=True)

    def _access_log(self, scope: Scope, ctx: dict, code: int, start: float) -> None:
        ctx["route"] = _route_template(scope)
        path = _redact_path(scope.get("path", ""))
        if code >= 500:
            level = logging.ERROR
        elif code >= 400 and code not in (401, 404):
            level = logging.WARNING
        elif path in _QUIET_PATHS or scope.get("method") == "OPTIONS":
            level = logging.DEBUG
        else:
            level = logging.INFO
        if not logger.isEnabledFor(level):
            return
        ip = None
        if self.client_ip is not None:
            try:
                ip = self.client_ip(Request(scope))
            except Exception:  # expected: never let IP parsing break the access line
                ip = None
        logger.log(
            level,
            "%s %s %s",
            scope.get("method"),
            path,
            code,
            extra={
                "method": scope.get("method"),
                "path": path,
                "status": code,
                "duration_ms": round((time.perf_counter() - start) * 1000, 1),
                "client_ip": ip,
            },
        )
