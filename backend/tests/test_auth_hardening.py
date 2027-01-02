from __future__ import annotations

import base64
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import dependencies
from app.config import settings
from app.main import client_ip


def _jwt(claims: dict) -> str:
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    return f"{enc({'alg': 'HS256'})}.{enc(claims)}.sig"


def test_third_party_oauth_tokens_are_rejected():
    with pytest.raises(HTTPException) as exc:
        dependencies.reject_third_party_oauth_token(_jwt({"sub": "u1", "client_id": "mcp-client"}))
    assert exc.value.status_code == 403


def test_first_party_session_tokens_pass():
    dependencies.reject_third_party_oauth_token(_jwt({"sub": "u1", "role": "authenticated"}))
    dependencies.reject_third_party_oauth_token("not-a-jwt")  # unparseable: left to GoTrue


def test_client_ip_uses_rightmost_forwarded_hop():
    req = SimpleNamespace(headers={"X-Forwarded-For": "6.6.6.6, 203.0.113.9"}, client=SimpleNamespace(host="10.42.0.1"))
    assert client_ip(req) == "203.0.113.9"  # the first entry is client-forgeable
    req = SimpleNamespace(headers={}, client=SimpleNamespace(host="10.42.0.1"))
    assert client_ip(req) == "10.42.0.1"


def test_dev_auth_fallback_only_for_local_supabase(monkeypatch):
    monkeypatch.setattr(settings, "APP_ENV", "development")
    monkeypatch.setattr(settings, "TEST_ATHLETE_ID", "ath-test")
    monkeypatch.setattr(settings, "SUPABASE_URL", "http://127.0.0.1:55321")
    assert dependencies._dev_auth_fallback_allowed() is True
    monkeypatch.setattr(settings, "SUPABASE_URL", "https://db.astrapheai.com")
    assert dependencies._dev_auth_fallback_allowed() is False
    monkeypatch.setattr(settings, "SUPABASE_URL", "http://127.0.0.1:55321")
    monkeypatch.setattr(settings, "APP_ENV", "production")
    assert dependencies._dev_auth_fallback_allowed() is False


def test_client_ip_prefers_cloudflare_connecting_ip():
    """Behind Cloudflare + ingress the right-most XFF hop is a proxy (review F5)."""
    req = SimpleNamespace(
        headers={"CF-Connecting-IP": "198.51.100.7", "X-Forwarded-For": "6.6.6.6, 172.70.1.2, 10.42.0.9"},
        client=SimpleNamespace(host="10.42.0.9"),
    )
    assert client_ip(req) == "198.51.100.7"


def test_client_ip_ignores_a_malformed_cloudflare_header():
    req = SimpleNamespace(
        headers={"CF-Connecting-IP": "not-an-ip", "X-Forwarded-For": "203.0.113.9"},
        client=SimpleNamespace(host="10.42.0.1"),
    )
    assert client_ip(req) == "203.0.113.9"


@pytest.mark.parametrize("peer", ["10.1.1.50", "192.168.1.20", "203.0.113.200", "10.43.0.12"])
def test_client_ip_ignores_proxy_headers_from_untrusted_peers(peer):
    """A LAN host or a LoadBalancer caller can't pick its own bucket (audit L1)."""
    req = SimpleNamespace(
        headers={"CF-Connecting-IP": "198.51.100.7", "X-Forwarded-For": "6.6.6.6, 198.51.100.8"},
        client=SimpleNamespace(host=peer),
    )
    assert client_ip(req) == peer


@pytest.mark.parametrize("peer", ["127.0.0.1", "::1", "10.42.3.4", "::ffff:10.42.3.4"])
def test_client_ip_trusts_default_proxy_peers(peer):
    req = SimpleNamespace(headers={"CF-Connecting-IP": "198.51.100.7"}, client=SimpleNamespace(host=peer))
    assert client_ip(req) == "198.51.100.7"


def test_trusted_proxy_cidrs_is_configurable(monkeypatch):
    monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "10.1.1.0/24, not-a-cidr")
    req = SimpleNamespace(headers={"CF-Connecting-IP": "198.51.100.7"}, client=SimpleNamespace(host="10.1.1.9"))
    assert client_ip(req) == "198.51.100.7"
    req = SimpleNamespace(headers={"CF-Connecting-IP": "198.51.100.7"}, client=SimpleNamespace(host="10.42.0.9"))
    assert client_ip(req) == "10.42.0.9"
    monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "")
    assert client_ip(req) == "10.42.0.9"


def test_client_ip_without_a_peer():
    req = SimpleNamespace(headers={"CF-Connecting-IP": "198.51.100.7"}, client=None)
    assert client_ip(req) == "unknown"
    req = SimpleNamespace(headers={"CF-Connecting-IP": "198.51.100.7"}, client=SimpleNamespace(host="testclient"))
    assert client_ip(req) == "testclient"


def test_production_refuses_to_start_with_whoop_sig_check_off(monkeypatch):
    """Audit L2: unsigned WHOOP webhooks can't be enabled in production."""
    import asyncio

    from app.main import validate_production_config

    monkeypatch.setattr(settings, "APP_ENV", "production")
    monkeypatch.setattr(settings, "TEST_ATHLETE_ID", None)
    monkeypatch.setattr(settings, "WHOOP_WEBHOOK_SKIP_SIG_CHECK", True)
    with pytest.raises(RuntimeError, match="WHOOP_WEBHOOK_SKIP_SIG_CHECK"):
        asyncio.run(validate_production_config())


def _origins_for(app_env: str, **extra_env: str) -> list[str]:
    import os
    import subprocess
    import sys
    from pathlib import Path

    env = {**os.environ, "APP_ENV": app_env, "ASTRAPHE_IGNORE_DOTENV": "1", "BACKGROUND_LOOPS_ENABLED": "false",
           "CORS_EXTRA_ORIGINS": "", **extra_env}
    out = subprocess.run(
        [sys.executable, "-c", "import json, app.main as m; print(json.dumps(m.ALLOWED_ORIGINS))"],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_production_cors_has_no_plain_localhost():
    prod = _origins_for("production")
    assert "capacitor://localhost" in prod  # the iOS app
    assert "https://app.astrapheai.com" in prod
    assert not [o for o in prod if o.startswith(("http://localhost", "http://127.0.0.1"))]
    dev = _origins_for("development")
    assert "http://localhost" in dev and "http://localhost:5173" in dev


def test_cors_extra_origins_https_only():
    prod = _origins_for("production")
    staged = _origins_for(
        "production", CORS_EXTRA_ORIGINS=" https://staging-app.web.app/ , http://evil.example, ,*"
    )
    assert staged == [*prod, "https://staging-app.web.app"]
