"""BearerIPRateLimit (astraphe_mcp/asgi.py): requests carrying a bearer token are limited
per client IP before the token is verified, so a flood of bearers never reaches GoTrue."""
from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from astraphe_mcp.asgi import BearerIPRateLimit, client_ip
from astraphe_mcp.config import settings
from astraphe_mcp.edge import EdgeHeaderMiddleware
from astraphe_mcp.auth.token_verifier import AstrapheTokenVerifier
from astraphe_mcp.server import build_mcp_server

HEADERS = {"Accept": "application/json, text/event-stream"}
BODY = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}


@pytest.fixture(autouse=True)
def in_memory_rate_limits(monkeypatch):
    """Keep buckets per test even if a developer's backend/.env sets REDIS_URL."""
    monkeypatch.setattr("app.core.redis.get_redis", lambda: None)


@pytest.fixture
def verify_calls(monkeypatch):
    calls = []

    async def reject(self, token):
        calls.append(token)
        return None

    monkeypatch.setattr(AstrapheTokenVerifier, "verify_token", reject)
    return calls


TRUSTED_PEER = "10.42.2.7"  # the astraphe-mcp svclb / flannel address in production


def _client(limit: int, peer: str = TRUSTED_PEER) -> TestClient:
    app = EdgeHeaderMiddleware(BearerIPRateLimit(build_mcp_server().streamable_http_app(), limit_rpm=limit))
    return TestClient(app, client=(peer, 50000))


def test_bearer_flood_from_one_ip_gets_429_before_verification(verify_calls):
    client = _client(limit=3)
    statuses = [
        client.post(
            "/mcp",
            json=BODY,
            headers={**HEADERS, "Authorization": f"Bearer junk-{i}", "CF-Connecting-IP": "203.0.113.7"},
        ).status_code
        for i in range(6)
    ]
    assert statuses == [401, 401, 401, 429, 429, 429]
    assert len(verify_calls) == 3  # the limited requests never reached the verifier


def test_429_carries_retry_after(verify_calls):
    client = _client(limit=0)
    resp = client.post("/mcp", json=BODY, headers={**HEADERS, "Authorization": "Bearer x"})
    assert resp.status_code == 429
    assert resp.headers["retry-after"] == "60"
    assert verify_calls == []


def test_other_ips_have_their_own_bucket(verify_calls):
    client = _client(limit=1)
    a = {**HEADERS, "Authorization": "Bearer x", "CF-Connecting-IP": "203.0.113.1"}
    b = {**HEADERS, "Authorization": "Bearer x", "CF-Connecting-IP": "203.0.113.2"}
    assert client.post("/mcp", json=BODY, headers=a).status_code == 401
    assert client.post("/mcp", json=BODY, headers=a).status_code == 429
    assert client.post("/mcp", json=BODY, headers=b).status_code == 401


def test_requests_without_a_bearer_are_not_counted(verify_calls):
    """Discovery and the initial 401 challenge stay reachable (no GoTrue call happens)."""
    client = _client(limit=0)
    assert client.get("/.well-known/oauth-protected-resource").status_code == 200
    resp = client.post("/mcp", json=BODY, headers=HEADERS)
    assert resp.status_code == 401
    assert "resource_metadata=" in resp.headers.get("www-authenticate", "")


def test_client_ip_prefers_cloudflare_then_rightmost_forwarded_hop():
    scope = {
        "headers": [(b"cf-connecting-ip", b"198.51.100.9"), (b"x-forwarded-for", b"1.1.1.1, 10.0.0.2")],
        "client": ("10.42.0.3", 1234),
    }
    assert client_ip(scope) == "198.51.100.9"
    scope["headers"] = [(b"cf-connecting-ip", b"not-an-ip"), (b"x-forwarded-for", b"1.1.1.1, 10.0.0.2")]
    assert client_ip(scope) == "10.0.0.2"
    scope["headers"] = []
    assert client_ip(scope) == "10.42.0.3"


SECRET = "c" * 64
SPOOF = [(b"cf-connecting-ip", b"198.51.100.9"), (b"x-forwarded-for", b"1.1.1.1, 198.51.100.8")]


@pytest.mark.parametrize("peer", ["10.1.1.50", "192.168.1.4", "203.0.113.1"])
def test_client_ip_ignores_proxy_headers_from_untrusted_peers(peer):
    assert client_ip({"headers": SPOOF, "client": (peer, 1)}) == peer


def test_client_ip_without_peer():
    assert client_ip({"headers": SPOOF}) == "unknown"


@pytest.fixture
def edge_secret(monkeypatch):
    monkeypatch.setattr(settings, "CLOUDFLARE_EDGE_SECRET", SECRET)
    monkeypatch.setattr(settings, "CLOUDFLARE_EDGE_ENFORCE", False)


@pytest.mark.parametrize("edge", [[(b"x-astraphe-edge", SECRET.encode())], [], [(b"x-astraphe-edge", b"wrong")]])
def test_rollout_mode_trusts_headers_by_cidr(edge_secret, edge):
    assert client_ip({"headers": SPOOF + edge, "client": ("10.42.0.3", 1)}) == "198.51.100.9"


@pytest.mark.parametrize(
    "edge,expected",
    [([(b"x-astraphe-edge", SECRET.encode())], "198.51.100.9"), ([], "10.42.0.3"), ([(b"x-astraphe-edge", b"wrong")], "10.42.0.3")],
)
def test_enforce_needs_a_valid_edge_header(edge_secret, monkeypatch, edge, expected):
    monkeypatch.setattr(settings, "CLOUDFLARE_EDGE_ENFORCE", True)
    assert client_ip({"headers": SPOOF + edge, "client": ("10.42.0.3", 1)}) == expected


def test_secret_unset_ignores_enforce(monkeypatch):
    monkeypatch.setattr(settings, "CLOUDFLARE_EDGE_SECRET", None)
    monkeypatch.setattr(settings, "CLOUDFLARE_EDGE_ENFORCE", True)
    assert client_ip({"headers": SPOOF, "client": ("10.42.0.3", 1)}) == "198.51.100.9"


def test_enforce_spoofers_through_the_lb_share_the_peer_bucket(edge_secret, monkeypatch, verify_calls):
    """Rotating CF-Connecting-IP from a LAN host no longer buys fresh buckets."""
    monkeypatch.setattr(settings, "CLOUDFLARE_EDGE_ENFORCE", True)
    client = _client(limit=1)
    a = {**HEADERS, "Authorization": "Bearer x", "CF-Connecting-IP": "203.0.113.1"}
    b = {**HEADERS, "Authorization": "Bearer x", "CF-Connecting-IP": "203.0.113.2"}
    assert client.post("/mcp", json=BODY, headers=a).status_code == 401
    assert client.post("/mcp", json=BODY, headers=b).status_code == 429
    good = {**b, "X-Astraphe-Edge": SECRET}
    assert client.post("/mcp", json=BODY, headers=good).status_code == 401  # real Cloudflare traffic


def test_edge_middleware_strips_header_and_counts(edge_secret):
    from astraphe_mcp.metrics import EDGE_HEADER

    seen = {}

    async def inner(scope, receive, send):
        seen.update(headers=dict(scope["headers"]))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    before = EDGE_HEADER.labels(result="invalid")._value.get()
    resp = TestClient(EdgeHeaderMiddleware(inner)).get("/", headers={"X-Astraphe-Edge": "nope"})
    assert b"x-astraphe-edge" not in seen["headers"]
    assert "x-astraphe-edge" not in resp.headers
    assert EDGE_HEADER.labels(result="invalid")._value.get() == before + 1


def test_edge_secret_not_logged(edge_secret, caplog, verify_calls):
    import logging

    with caplog.at_level(logging.DEBUG):
        _client(limit=0).post("/mcp", json=BODY, headers={**HEADERS, "Authorization": "Bearer x", "X-Astraphe-Edge": SECRET})
    assert SECRET not in "\n".join(f"{r.getMessage()} {vars(r)}" for r in caplog.records)


def test_enforce_without_secret_refused_in_production(monkeypatch, caplog):
    from astraphe_mcp.edge import check_config

    monkeypatch.setattr(settings, "CLOUDFLARE_EDGE_SECRET", None)
    monkeypatch.setattr(settings, "CLOUDFLARE_EDGE_ENFORCE", True)
    monkeypatch.setattr(settings, "APP_ENV", "production")
    with pytest.raises(RuntimeError, match="CLOUDFLARE_EDGE_ENFORCE"):
        check_config()
    monkeypatch.setattr(settings, "APP_ENV", "development")
    check_config()  # warns only
    assert any("no edge check runs" in r.getMessage() for r in caplog.records)
