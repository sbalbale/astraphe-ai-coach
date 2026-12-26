"""Request body size cap for upload routes, enforced before anything parses the body.

Starlette spools a multipart body to disk while it parses the form, and FastAPI does
that before the route's dependencies (auth included) run. A route-level size check
therefore comes too late: an unauthenticated client can make the server write up to
whatever the proxy allows (Cloudflare: ~100 MB) per request. This pure ASGI middleware
sits in front of the app and, for the configured path prefixes:

- rejects with 413 at once when Content-Length is over the limit, without reading the body;
- otherwise (chunked or missing Content-Length, or a client that sends more than it
  declared) counts bytes as they pass through ``receive`` and, once the limit is
  passed, answers 413 and stops the app from reading further. Nothing is buffered here.

If the app has already started its response when the limit is passed, a 413 can no
longer be sent; the middleware then raises so the server drops the connection.
"""
from __future__ import annotations

import json
from collections.abc import Iterable

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.security_headers import SECURITY_HEADERS

_SECURITY_HEADER_PAIRS = [(k.lower().encode(), v.encode()) for k, v in SECURITY_HEADERS.items()]


class BodyTooLarge(Exception):
    """Raised into the app (from ``receive``) once a request body passes the limit."""


def _too_large_response(limit: int) -> tuple[Message, Message]:
    body = json.dumps({"detail": f"Request body too large (max {limit} bytes)"}).encode()
    start = {
        "type": "http.response.start",
        "status": 413,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            (b"connection", b"close"),
            # This middleware sits outside SecurityHeadersMiddleware, so add its headers here.
            *_SECURITY_HEADER_PAIRS,
        ],
    }
    return start, {"type": "http.response.body", "body": body, "more_body": False}


class _PrefixRoute:
    """Stand-in for scope["route"] when we answer before the router runs.

    RequestContextMiddleware labels access logs and metrics with scope["route"].path.
    A 413 sent on Content-Length alone never reaches the router, so without this it
    would be labelled "unmatched" while a mid-stream 413 gets the route template. The
    matched prefix is one of a fixed, configured set, so the label stays bounded.
    """

    def __init__(self, path: str) -> None:
        self.path = path


class BodySizeLimitMiddleware:
    def __init__(self, app: ASGIApp, *, max_bytes: int, path_prefixes: Iterable[str]) -> None:
        self.app = app
        self.max_bytes = max_bytes
        self.path_prefixes = tuple(path_prefixes)

    def _matched_prefix(self, scope: Scope) -> str | None:
        if scope["type"] != "http":
            return None
        path = scope.get("path", "")
        for p in self.path_prefixes:
            if path == p or path.startswith(p.rstrip("/") + "/"):
                return p
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        prefix = self._matched_prefix(scope)
        if prefix is None:
            await self.app(scope, receive, send)
            return

        def label_route() -> None:
            # Mid-stream the router has already set scope["route"]; keep that one.
            scope.setdefault("route", _PrefixRoute(prefix))

        limit = self.max_bytes
        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:  # expected: malformed header; the streaming count still applies
                    break
                if declared > limit:
                    label_route()
                    start, body = _too_large_response(limit)
                    await send(start)
                    await send(body)
                    return
                break

        received = 0
        response_started = False
        rejected = False  # we sent the 413; drop whatever the app tries to send after it

        async def limited_receive() -> Message:
            nonlocal received, rejected
            if rejected:
                raise BodyTooLarge()
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    if not response_started:
                        label_route()
                        start, body = _too_large_response(limit)
                        await send(start)
                        await send(body)
                        rejected = True
                    raise BodyTooLarge()
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal response_started
            if rejected:
                return
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except Exception:
            # The app may wrap BodyTooLarge (FastAPI turns body-parse errors into a 400),
            # so key off our own flag: once the 413 is out, nothing else matters.
            if rejected:
                return
            # Limit passed after the response started: re-raise so the server closes
            # the connection (no 413 possible). Any other error propagates as before.
            raise
