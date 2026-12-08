"""BearerIPRateLimit (astraphe_mcp/asgi.py): requests carrying a bearer token are limited
per client IP before the token is verified, so a flood of bearers never reaches GoTrue."""
from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from astraphe_mcp.asgi import BearerIPRateLimit, client_ip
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


def _client(limit: int) -> TestClient:
    return TestClient(BearerIPRateLimit(build_mcp_server().streamable_http_app(), limit_rpm=limit))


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
        "client": ("10.0.0.3", 1234),
    }
    assert client_ip(scope) == "198.51.100.9"
    scope["headers"] = [(b"cf-connecting-ip", b"not-an-ip"), (b"x-forwarded-for", b"1.1.1.1, 10.0.0.2")]
    assert client_ip(scope) == "10.0.0.2"
    scope["headers"] = []
    assert client_ip(scope) == "10.0.0.3"
