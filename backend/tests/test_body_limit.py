"""BodySizeLimitMiddleware: upload bodies are capped before anything parses them."""
from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI, Request, UploadFile
from fastapi.testclient import TestClient

from app.core.body_limit import BodySizeLimitMiddleware

LIMIT = 1000


def _make_app():
    calls = {"upload": 0, "other": 0}
    inner = FastAPI()

    @inner.post("/upload")
    async def upload(file: UploadFile):
        calls["upload"] += 1
        data = await file.read()
        return {"size": len(data), "head": data[:4].decode()}

    @inner.post("/raw")
    async def raw(request: Request):
        data = await request.body()  # reads the stream itself; must never get past this
        calls["upload"] += 1
        return {"size": len(data)}

    @inner.post("/other")
    async def other(request: Request):
        calls["other"] += 1
        return {"size": len(await request.body())}

    inner.add_middleware(BodySizeLimitMiddleware, max_bytes=LIMIT, path_prefixes=("/upload", "/raw"))
    return inner, calls


def _chunks(total: int, size: int = 100):
    sent = 0
    while sent < total:
        n = min(size, total - sent)
        sent += n
        yield b"x" * n


def test_content_length_over_limit_is_rejected_before_the_handler():
    app, calls = _make_app()
    with TestClient(app) as c:
        r = c.post("/upload", files={"file": ("a.pdf", b"x" * (LIMIT * 2))})
    assert r.status_code == 413
    assert "too large" in r.json()["detail"]
    assert calls["upload"] == 0


def test_chunked_body_over_limit_is_rejected():
    app, calls = _make_app()
    with TestClient(app) as c:
        r = c.post("/raw", content=_chunks(LIMIT * 5))
    assert r.status_code == 413
    assert calls["upload"] == 0


def test_chunked_multipart_over_limit_is_rejected():
    app, calls = _make_app()
    boundary = "b0undary"
    head = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.pdf\"\r\n"
            "Content-Type: application/pdf\r\n\r\n").encode()

    def gen():
        yield head
        yield from _chunks(LIMIT * 5)
        yield f"\r\n--{boundary}--\r\n".encode()

    with TestClient(app) as c:
        r = c.post("/upload", content=gen(), headers={"content-type": f"multipart/form-data; boundary={boundary}"})
    assert r.status_code == 413
    assert calls["upload"] == 0


def test_under_limit_passes_through_intact():
    app, calls = _make_app()
    with TestClient(app) as c:
        r = c.post("/upload", files={"file": ("a.pdf", b"%PDF" + b"y" * 400)})
        r2 = c.post("/raw", content=_chunks(LIMIT))  # exactly at the limit, chunked
    assert r.status_code == 200 and r.json() == {"size": 404, "head": "%PDF"}
    assert r2.status_code == 200 and r2.json() == {"size": LIMIT}
    assert calls["upload"] == 2


def test_other_routes_are_unaffected():
    app, calls = _make_app()
    with TestClient(app) as c:
        r = c.post("/other", content=b"z" * (LIMIT * 10))
        r2 = c.post("/uploadx", content=b"z" * (LIMIT * 10))  # prefix match is per path segment
    assert r.status_code == 200 and r.json() == {"size": LIMIT * 10}
    assert r2.status_code == 404
    assert calls["other"] == 1


def _drive(app, path, chunks, headers=()):
    """Run one request through the ASGI app; return (sent messages, chunks consumed)."""
    consumed = 0
    sent = []
    pending = list(chunks)

    async def receive():
        nonlocal consumed
        if not pending:
            return {"type": "http.request", "body": b"", "more_body": False}
        consumed += 1
        body = pending.pop(0)
        return {"type": "http.request", "body": body, "more_body": bool(pending)}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": path, "raw_path": path.encode(),
             "query_string": b"", "headers": list(headers), "http_version": "1.1",
             "scheme": "http", "server": ("test", 80), "client": ("1.2.3.4", 1), "root_path": ""}
    asyncio.run(app(scope, receive, send))
    return sent, consumed


def test_chunked_body_is_not_read_past_the_limit():
    app, _ = _make_app()
    chunks = [b"x" * 100 for _ in range(1000)]  # 100 KB against a 1 KB cap
    sent, consumed = _drive(app, "/raw", chunks)
    assert sent[0]["status"] == 413
    assert consumed == LIMIT // 100 + 1  # stopped on the first chunk over the limit
    assert len([m for m in sent if m["type"] == "http.response.start"]) == 1


def test_declared_length_over_limit_reads_nothing():
    app, _ = _make_app()
    sent, consumed = _drive(app, "/upload", [b"x" * 100] * 50, headers=[(b"content-length", b"5000")])
    assert sent[0]["status"] == 413
    assert consumed == 0


def test_limit_passed_after_response_started_closes_the_connection():
    async def streaming_echo(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        while True:
            msg = await receive()
            await send({"type": "http.response.body", "body": b".", "more_body": True})
            if not msg.get("more_body"):
                break
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    app = BodySizeLimitMiddleware(streaming_echo, max_bytes=LIMIT, path_prefixes=("/s",))
    from app.core.body_limit import BodyTooLarge
    with pytest.raises(BodyTooLarge):
        _drive(app, "/s", [b"x" * 600, b"x" * 600, b"x" * 600])


def test_real_app_rejects_unauthenticated_oversized_upload_without_reading_it():
    from app.main import app as real_app
    from app.config import settings

    limit = settings.UPLOAD_MAX_BODY_BYTES
    chunk = b"x" * (1024 * 1024)
    # A well-formed multipart part, so the form parser keeps reading (a malformed preamble
    # makes some python-multipart versions fail fast with 400 before the cap is reached).
    head = (b"--zz\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.pdf\"\r\n"
            b"Content-Type: application/pdf\r\n\r\n")
    chunks = [head] + [chunk] * ((limit // len(chunk)) + 20)  # ~20 MB past the cap, chunked, no auth
    sent, consumed = _drive(real_app, "/v1/coach/upload-document", chunks,
                            headers=[(b"content-type", b"multipart/form-data; boundary=zz")])
    start = next(m for m in sent if m["type"] == "http.response.start")
    assert start["status"] == 413
    assert consumed <= limit // len(chunk) + 2  # the part header plus chunks up to the cap


def _headers(start):
    return {k.decode().lower(): v.decode() for k, v in start["headers"]}


def test_413_carries_the_security_headers():
    from app.core.security_headers import SECURITY_HEADERS

    app, _ = _make_app()
    by_length, _ = _drive(app, "/upload", [b"x"], headers=[(b"content-length", b"5000")])
    mid_stream, _ = _drive(app, "/raw", [b"x" * 600, b"x" * 600])
    for sent in (by_length, mid_stream):
        assert sent[0]["status"] == 413
        headers = _headers(sent[0])
        for name, value in SECURITY_HEADERS.items():
            assert headers[name.lower()] == value


def test_both_kinds_of_413_get_the_same_route_label(monkeypatch):
    """Metrics label a request with scope["route"].path, or "unmatched" when it's unset."""
    from app.core import metrics
    from app.main import app as real_app

    recorded = []
    monkeypatch.setattr(metrics, "record_http_request",
                        lambda method, route, status, duration: recorded.append((route, status)))
    path = "/v1/coach/upload-document"
    multipart = (b"content-type", b"multipart/form-data; boundary=zz")
    head = (b"--zz\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.pdf\"\r\n"
            b"Content-Type: application/pdf\r\n\r\n")
    chunk = b"x" * (1024 * 1024)

    # Declared length over the cap: answered before the router runs.
    sent, consumed = _drive(real_app, path, [b"x"], headers=[(b"content-length", b"999999999"), multipart])
    assert sent[0]["status"] == 413 and consumed == 0
    # No length, cap passed mid-stream: the router has already matched the route.
    sent, _ = _drive(real_app, path, [head] + [chunk] * 13, headers=[multipart])
    assert next(m for m in sent if m["type"] == "http.response.start")["status"] == 413

    assert recorded == [(path, 413), (path, 413)]


_WEBHOOKS = ("/v1/sync/garmin/webhook/hook-tok", "/v1/sync/whoop/webhook", "/v1/sync/strava/webhook")


@pytest.fixture(autouse=True)
def _garmin_hook_token(monkeypatch):
    """Garmin's data webhook is the path-token route; give it the token the paths use."""
    from app.config import settings

    monkeypatch.setattr(settings, "GARMIN_WEBHOOK_PATH_TOKEN", "hook-tok")


def _cap(path):
    from app.config import settings

    if path.startswith("/v1/sync/garmin/"):
        return settings.GARMIN_WEBHOOK_MAX_BODY_BYTES
    return settings.WEBHOOK_MAX_BODY_BYTES


@pytest.mark.parametrize("path", _WEBHOOKS)
def test_oversized_webhook_by_content_length_is_rejected_unread(path):
    from app.config import settings
    from app.main import app as real_app

    declared = str(_cap(path) + 1).encode()
    sent, consumed = _drive(real_app, path, [b"{}"],
                            headers=[(b"content-length", declared), (b"content-type", b"application/json")])
    assert sent[0]["status"] == 413
    assert consumed == 0  # not one body chunk reached the handler


@pytest.mark.parametrize("path", _WEBHOOKS)
def test_oversized_chunked_webhook_is_stopped_at_the_cap(path):
    from app.config import settings
    from app.main import app as real_app

    chunk = b" " * (64 * 1024)
    chunks = [b"{"] + [chunk] * ((_cap(path) // len(chunk)) * 4)
    sent, consumed = _drive(real_app, path, chunks, headers=[(b"content-type", b"application/json")])
    assert next(m for m in sent if m["type"] == "http.response.start")["status"] == 413
    assert consumed <= _cap(path) // len(chunk) + 2


def test_normal_webhook_payload_reaches_the_handler():
    """A Garmin push under the cap is read and processed as before."""
    import json
    from unittest.mock import AsyncMock, MagicMock, patch

    from app.dependencies import get_admin_db
    from app.main import app as real_app
    from app.routers import sync as sync_router

    body = json.dumps({"activities": [{"userId": f"u{i}", "activityId": i} for i in range(200)]}).encode()
    real_app.dependency_overrides[get_admin_db] = lambda: MagicMock()
    try:
        with patch.object(sync_router.garmin_official_ingest, "process_notification", AsyncMock()) as ingest:
            r = TestClient(real_app).post("/v1/sync/garmin/webhook/hook-tok", content=body,
                       headers={"content-type": "application/json"})
    finally:
        real_app.dependency_overrides = {}
    assert r.status_code == 200
    assert len(ingest.await_args.args[0]["activities"]) == 200  # the whole body was parsed


# --- Per-prefix limits and the default cap --------------------------------------


def _limits_app():
    async def echo(scope, receive, send):
        total = 0
        while True:
            m = await receive()
            total += len(m.get("body", b""))
            if not m.get("more_body"):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": str(total).encode()})

    return BodySizeLimitMiddleware(
        echo,
        limits={"/a": 500, "/a/big": 5000},
        default_max_bytes=100,
    )


@pytest.mark.parametrize(
    "path,size,status",
    [
        ("/a", 500, 200),
        ("/a/x", 501, 413),
        ("/a/big", 5000, 200),  # the longer prefix wins over /a
        ("/a/big/y", 5001, 413),
        ("/other", 100, 200),  # default cap
        ("/other", 101, 413),
        ("/abig", 101, 413),  # not under /a: a prefix match needs a path boundary
    ],
)
def test_longest_prefix_sets_the_limit_and_the_default_covers_the_rest(path, size, status):
    app = _limits_app()
    # Chunked (no Content-Length) ...
    sent, _ = _drive(app, path, [b"x"] * size)
    assert sent[0]["status"] == status
    # ... and declared.
    sent, consumed = _drive(app, path, [b"x" * size], headers=[(b"content-length", str(size).encode())])
    assert sent[0]["status"] == status
    if status == 413:
        assert consumed == 0


def _real_cap(path):
    from app.config import settings

    return {
        "/v1/notifications/token": settings.DEFAULT_MAX_BODY_BYTES,
        "/v1/workouts": settings.DEFAULT_MAX_BODY_BYTES,
        "/v1/coach/message": settings.COACH_MAX_BODY_BYTES,
        "/v1/healthkit/sync": settings.HEALTHKIT_MAX_BODY_BYTES,
        "/v1/client-log": settings.CLIENT_LOG_MAX_BODY_BYTES,
        "/v1/coach/upload-document": settings.UPLOAD_MAX_BODY_BYTES,
    }[path]


@pytest.mark.parametrize(
    "path",
    ["/v1/notifications/token", "/v1/workouts", "/v1/coach/message", "/v1/healthkit/sync", "/v1/client-log"],
)
def test_real_app_caps_json_bodies_before_auth(path):
    """Every route has a cap now, not only uploads and webhooks: JSON is otherwise parsed
    before auth runs."""
    from app.main import app as real_app

    cap = _real_cap(path)
    json_ct = (b"content-type", b"application/json")
    sent, consumed = _drive(real_app, path, [b"{}"], headers=[(b"content-length", str(cap + 1).encode()), json_ct])
    assert sent[0]["status"] == 413 and consumed == 0
    chunk = b" " * (64 * 1024)
    sent, consumed = _drive(real_app, path, [b"{"] + [chunk] * (cap // len(chunk) + 4), headers=[json_ct])
    assert next(m for m in sent if m["type"] == "http.response.start")["status"] == 413
    assert consumed <= cap // len(chunk) + 2


def test_real_app_default_cap_leaves_room_for_the_larger_routes():
    """A body over the default but under the route's own cap reaches the route (which then
    answers 401/403 for the missing token, not 413)."""
    from app.config import settings
    from app.main import app as real_app

    size = settings.DEFAULT_MAX_BODY_BYTES + 1
    for path in ("/v1/coach/message", "/v1/healthkit/sync", "/v1/coach/upload-document"):
        assert _real_cap(path) > size
        sent, _ = _drive(real_app, path, [b" " * size],
                         headers=[(b"content-length", str(size).encode()), (b"content-type", b"application/json")])
        assert sent[0]["status"] != 413, path
