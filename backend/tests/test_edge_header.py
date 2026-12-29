"""Cloudflare edge header (app/core/edge.py) and its effect on client_ip (audit L1)."""
from __future__ import annotations

import logging
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.core import edge, metrics
from app.main import app, client_ip

SECRET = "a" * 64
TRUSTED_PEER = "10.42.1.154"  # svclb / flannel address seen in production


def _req(headers: dict, peer: str = TRUSTED_PEER):
    return SimpleNamespace(headers=headers, client=SimpleNamespace(host=peer))


@pytest.fixture
def secret(monkeypatch):
    monkeypatch.setattr(settings, "CLOUDFLARE_EDGE_SECRET", SECRET)
    monkeypatch.setattr(settings, "CLOUDFLARE_EDGE_ENFORCE", False)


@pytest.fixture
def enforce(secret, monkeypatch):
    monkeypatch.setattr(settings, "CLOUDFLARE_EDGE_ENFORCE", True)


def test_classify():
    assert edge.classify("x") is None  # no secret configured


@pytest.mark.parametrize(
    "value,expected",
    [(SECRET, "valid"), (f" {SECRET} ", "valid"), (None, "missing"), ("", "missing"), ("b" * 64, "invalid"), (SECRET[:-1], "invalid")],
)
def test_classify_with_secret(secret, value, expected):
    assert edge.classify(value) == expected


def test_secret_unset_keeps_cidr_only_behaviour(monkeypatch):
    monkeypatch.setattr(settings, "CLOUDFLARE_EDGE_SECRET", None)
    monkeypatch.setattr(settings, "CLOUDFLARE_EDGE_ENFORCE", True)  # no secret: nothing to enforce
    assert client_ip(_req({"CF-Connecting-IP": "198.51.100.7"})) == "198.51.100.7"


@pytest.mark.parametrize("header", [{"X-Astraphe-Edge": SECRET}, {}, {"X-Astraphe-Edge": "wrong"}])
def test_rollout_mode_trusts_cidr_whatever_the_header(secret, header):
    assert client_ip(_req({"CF-Connecting-IP": "198.51.100.7", **header})) == "198.51.100.7"


def test_enforce_valid_header_uses_cloudflare_ip(enforce):
    req = _req({"CF-Connecting-IP": "198.51.100.7", "X-Astraphe-Edge": SECRET})
    assert client_ip(req) == "198.51.100.7"


@pytest.mark.parametrize("header", [{}, {"X-Astraphe-Edge": "wrong"}, {"X-Astraphe-Edge": ""}])
def test_enforce_spoofed_cloudflare_ip_without_valid_header_uses_peer(enforce, header):
    """A LAN client through NPM / the LB arrives from a trusted 10.42.x peer."""
    req = _req({"CF-Connecting-IP": "198.51.100.7", "X-Forwarded-For": "6.6.6.6, 198.51.100.8", **header})
    assert client_ip(req) == TRUSTED_PEER


def test_enforce_untrusted_peer_still_uses_peer(enforce):
    req = _req({"CF-Connecting-IP": "198.51.100.7", "X-Astraphe-Edge": SECRET}, peer="10.1.1.50")
    assert client_ip(req) == "10.1.1.50"


def _echo_app():
    seen = {}

    async def inner(scope, receive, send):
        seen["headers"] = dict(scope["headers"])
        seen["verdict"] = scope.get(edge.SCOPE_KEY)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    return edge.EdgeHeaderMiddleware(inner), seen


@pytest.mark.parametrize("value,expected", [(SECRET, "valid"), (None, "missing"), ("nope", "invalid")])
def test_middleware_strips_header_records_verdict_and_counts(secret, value, expected):
    mw, seen = _echo_app()
    before = metrics.EDGE_HEADER.labels(result=expected)._value.get()
    headers = {"X-Astraphe-Edge": value} if value is not None else {}
    TestClient(mw).get("/x", headers=headers)
    assert b"x-astraphe-edge" not in seen["headers"]
    assert seen["verdict"] == expected
    assert metrics.EDGE_HEADER.labels(result=expected)._value.get() == before + 1


def test_middleware_without_secret_strips_and_does_not_count(monkeypatch):
    monkeypatch.setattr(settings, "CLOUDFLARE_EDGE_SECRET", None)
    mw, seen = _echo_app()
    TestClient(mw).get("/x", headers={"X-Astraphe-Edge": "whatever"})
    assert b"x-astraphe-edge" not in seen["headers"] and seen["verdict"] is None


def test_periodic_summary_log(secret, monkeypatch, caplog):
    # Relative to now: CI runners are fresh VMs, so time.monotonic() can be under 300 s.
    monkeypatch.setattr(edge, "_last_summary", time.monotonic() - edge._SUMMARY_INTERVAL_SECONDS - 1)
    with caplog.at_level(logging.INFO, logger="app.core.edge"):
        edge._record("valid")
    line = next(r.getMessage() for r in caplog.records if "[edge]" in r.getMessage())
    assert "enforce=False" in line and SECRET not in line


def test_secret_never_reaches_logs_or_responses(secret, caplog):
    """Full app: access log, errors and the response must not carry the header or secret."""
    with caplog.at_level(logging.DEBUG):
        resp = TestClient(app).get(
            "/v1/no-such-route", headers={"X-Astraphe-Edge": SECRET, "CF-Connecting-IP": "198.51.100.7"}
        )
    assert SECRET not in resp.text
    assert all(SECRET not in v and "astraphe-edge" not in k.lower() for k, v in resp.headers.items())
    logged = "\n".join(f"{r.getMessage()} {vars(r)}" for r in caplog.records)
    assert SECRET not in logged


def _access_ips(caplog):
    return [getattr(r, "client_ip", None) for r in caplog.records if r.name == "app.access"]


@pytest.mark.parametrize(
    "header,expected",
    [({"X-Astraphe-Edge": SECRET}, "198.51.100.7"), ({}, TRUSTED_PEER), ({"X-Astraphe-Edge": "wrong"}, TRUSTED_PEER)],
)
def test_full_stack_enforce_keys_on_peer_without_valid_header(enforce, caplog, header, expected):
    client = TestClient(app, client=(TRUSTED_PEER, 50000))
    with caplog.at_level(logging.INFO, logger="app.access"):
        client.get("/v1/no-such-route", headers={"CF-Connecting-IP": "198.51.100.7", **header})
    assert _access_ips(caplog)[-1] == expected


def test_production_refuses_enforce_without_secret(monkeypatch):
    import asyncio

    from app.main import validate_production_config

    monkeypatch.setattr(settings, "APP_ENV", "production")
    monkeypatch.setattr(settings, "TEST_ATHLETE_ID", None)
    monkeypatch.setattr(settings, "CLOUDFLARE_EDGE_SECRET", None)
    monkeypatch.setattr(settings, "CLOUDFLARE_EDGE_ENFORCE", True)
    with pytest.raises(RuntimeError, match="CLOUDFLARE_EDGE_ENFORCE"):
        asyncio.run(validate_production_config())
