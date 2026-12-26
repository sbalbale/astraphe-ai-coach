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
        ],
    }
    return start, {"type": "http.response.body", "body": body, "more_body": False}


class BodySizeLimitMiddleware:
    def __init__(self, app: ASGIApp, *, max_bytes: int, path_prefixes: Iterable[str]) -> None:
        self.app = app
        self.max_bytes = max_bytes
        self.path_prefixes = tuple(path_prefixes)

    def _applies(self, scope: Scope) -> bool:
        if scope["type"] != "http" or not self.path_prefixes:
            return False
        path = scope.get("path", "")
        return any(path == p or path.startswith(p.rstrip("/") + "/") for p in self.path_prefixes)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self._applies(scope):
            await self.app(scope, receive, send)
            return

        limit = self.max_bytes
        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:  # expected: malformed header; the streaming count still applies
                    break
                if declared > limit:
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
