from __future__ import annotations

import json
import time
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

import app.services.apns as apns
from app.config import settings

TOKEN = "a1" * 32  # 64 hex chars, like a real device token


@pytest.fixture
def p8_key():
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return key, pem


@pytest.fixture
def configured(monkeypatch, p8_key):
    _, pem = p8_key
    monkeypatch.setattr(settings, "APNS_KEY_P8", pem)
    monkeypatch.setattr(settings, "APNS_KEY_ID", "KEYID12345")
    monkeypatch.setattr(settings, "APNS_TEAM_ID", "TEAMID6789")
    monkeypatch.setattr(settings, "APNS_BUNDLE_ID", "com.astraphe.coach")
    monkeypatch.setattr(settings, "APNS_USE_SANDBOX", False)
    apns._reset_provider_token()
    yield p8_key
    apns._reset_provider_token()


class _Response:
    def __init__(self, status: int, reason: str | None = None):
        self.status_code = status
        self._reason = reason

    def json(self):
        if self._reason is None:
            raise ValueError("no body")
        return {"reason": self._reason}


class _Client:
    """Records posts and answers with the queued responses."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def post(self, url, content=None, headers=None):
        self.calls.append({"url": url, "content": content, "headers": headers})
        return self.responses.pop(0)


def _use_client(monkeypatch, client):
    monkeypatch.setattr(apns, "_http_client", lambda: client)


def test_off_without_credentials(monkeypatch):
    monkeypatch.setattr(settings, "APNS_KEY_P8", None)
    monkeypatch.setattr(settings, "APNS_KEY_ID", None)
    monkeypatch.setattr(settings, "APNS_TEAM_ID", None)
    client = _Client()
    _use_client(monkeypatch, client)

    assert apns.apns_configured() is False
    assert apns.send_apns(TOKEN, "T", "B") is False
    assert client.calls == []


def test_off_when_one_credential_missing(monkeypatch, configured):
    monkeypatch.setattr(settings, "APNS_TEAM_ID", "")
    assert apns.apns_configured() is False


def test_is_apns_token():
    assert apns.is_apns_token(TOKEN)
    assert apns.is_apns_token("AB" * 50)
    assert not apns.is_apns_token("ab" * 10)  # too short
    assert not apns.is_apns_token("fcm-token:APA91bH" + "x" * 140)
    assert not apns.is_apns_token(TOKEN + "/../x")
    assert not apns.is_apns_token(TOKEN + "\n")  # `$` would match before a final newline
    assert not apns.is_apns_token(None)


def test_provider_token_is_es256_with_kid_and_cached(configured):
    key, _ = configured
    first = apns._provider_token(now=1_000_000)

    header = jwt.get_unverified_header(first)
    assert header["alg"] == "ES256"
    assert header["kid"] == "KEYID12345"
    claims = jwt.decode(first, key.public_key(), algorithms=["ES256"])
    assert claims == {"iss": "TEAMID6789", "iat": 1_000_000}

    # Reused for 50 minutes, then minted again.
    assert apns._provider_token(now=1_000_000 + 49 * 60) == first
    refreshed = apns._provider_token(now=1_000_000 + 51 * 60)
    assert refreshed != first
    assert jwt.decode(refreshed, key.public_key(), algorithms=["ES256"])["iat"] == 1_000_000 + 51 * 60


def test_private_key_accepts_escaped_newlines(monkeypatch, configured):
    key, pem = configured
    monkeypatch.setattr(settings, "APNS_KEY_P8", pem.replace("\n", "\\n"))
    apns._reset_provider_token()
    token = apns._provider_token(now=5)
    assert jwt.decode(token, key.public_key(), algorithms=["ES256"])["iss"] == "TEAMID6789"


def test_send_success_production_host_and_headers(monkeypatch, configured):
    client = _Client(_Response(200))
    _use_client(monkeypatch, client)

    data = {"url": "/chat?conversation=c1", "conversation_id": "c1", "type": "reply", "n": 3}
    assert apns.send_apns(TOKEN, "Astraphe AI Coach", "New message", data) is True

    call = client.calls[0]
    assert call["url"] == f"https://api.push.apple.com/3/device/{TOKEN}"
    h = call["headers"]
    assert h["apns-topic"] == "com.astraphe.coach"
    assert h["apns-push-type"] == "alert"
    assert h["apns-priority"] == "10"
    assert h["authorization"].startswith("bearer ")
    body = json.loads(call["content"])
    assert body["aps"] == {"alert": {"title": "Astraphe AI Coach", "body": "New message"}, "sound": "default"}
    # Data keys at the top level (Capacitor's notification.data), as strings like FCM.
    assert body["conversation_id"] == "c1"
    assert body["url"] == "/chat?conversation=c1"
    assert body["n"] == "3"


def test_send_uses_sandbox_host_when_set(monkeypatch, configured):
    monkeypatch.setattr(settings, "APNS_USE_SANDBOX", True)
    client = _Client(_Response(200))
    _use_client(monkeypatch, client)

    assert apns.send_apns(TOKEN, "T", "B") is True
    assert client.calls[0]["url"].startswith("https://api.sandbox.push.apple.com/3/device/")


@pytest.mark.parametrize(
    "status,reason",
    [(410, "Unregistered"), (410, None), (400, "BadDeviceToken")],
)
def test_dead_token_is_reported_gone(monkeypatch, configured, status, reason):
    _use_client(monkeypatch, _Client(_Response(status, reason)))
    assert apns.send_apns(TOKEN, "T", "B") == apns.TOKEN_GONE


@pytest.mark.parametrize(
    "status,reason",
    [(400, "DeviceTokenNotForTopic"), (400, "PayloadTooLarge"), (429, "TooManyRequests"), (500, None), (503, "ServiceUnavailable")],
)
def test_other_errors_are_plain_failures(monkeypatch, configured, status, reason):
    _use_client(monkeypatch, _Client(_Response(status, reason)))
    assert apns.send_apns(TOKEN, "T", "B") is False


def test_expired_provider_token_is_minted_again_and_retried_once(monkeypatch, configured):
    client = _Client(_Response(403, "ExpiredProviderToken"), _Response(200))
    _use_client(monkeypatch, client)
    # A cached JWT older than Apple's 20-minute minimum refresh interval.
    apns._jwt_cache = ("stale-jwt", time.time() - 30 * 60)  # 30 min old: still in use, replaceable

    assert apns.send_apns(TOKEN, "T", "B") is True
    assert len(client.calls) == 2
    assert client.calls[0]["headers"]["authorization"] == "bearer stale-jwt"
    assert client.calls[1]["headers"]["authorization"] != "bearer stale-jwt"


def test_invalid_provider_token_is_not_retried(monkeypatch, configured):
    client = _Client(_Response(403, "InvalidProviderToken"))
    _use_client(monkeypatch, client)
    apns._jwt_cache = ("old-jwt", time.time() - 30 * 60)

    assert apns.send_apns(TOKEN, "T", "B") is False
    assert len(client.calls) == 1
    assert apns._jwt_cache is None


def test_fresh_rejected_provider_token_is_kept_to_avoid_429s(monkeypatch, configured):
    """A wrong key id or clock skew: re-minting on every send would hit Apple's 20-minute
    refresh limit (429 TooManyProviderTokenUpdates), so a fresh token is kept and not retried."""
    client = _Client(_Response(403, "ExpiredProviderToken"), _Response(403, "InvalidProviderToken"))
    _use_client(monkeypatch, client)

    assert apns.send_apns(TOKEN, "T", "B") is False
    first_jwt = apns._jwt_cache[0]
    assert apns.send_apns(TOKEN, "T", "B") is False
    assert len(client.calls) == 2
    assert apns._jwt_cache[0] == first_jwt
    assert client.calls[1]["headers"]["authorization"] == f"bearer {first_jwt}"


def test_oversized_title_is_not_sent(monkeypatch, configured):
    client = _Client()
    _use_client(monkeypatch, client)
    assert apns.send_apns(TOKEN, "T" * 5000, "B") is False
    assert client.calls == []


def test_network_error_is_a_failure_not_a_raise(monkeypatch, configured):
    class _Broken:
        def post(self, *a, **k):
            raise OSError("connection reset")

    _use_client(monkeypatch, _Broken())
    assert apns.send_apns(TOKEN, "T", "B") is False


def test_non_hex_token_is_never_sent(monkeypatch, configured):
    client = _Client()
    _use_client(monkeypatch, client)
    assert apns.send_apns("not/a/token", "T", "B") is False
    assert client.calls == []


def test_payload_is_kept_under_4kb():
    raw = apns.build_payload("T", "é" * 5000, {"url": "/x"})
    assert len(raw) <= 4096
    body = json.loads(raw)
    assert body["aps"]["alert"]["body"].endswith("…")
    assert body["url"] == "/x"


def test_payload_data_cannot_override_aps():
    body = json.loads(apns.build_payload("T", "B", {"aps": "x", "type": "test"}))
    assert body["aps"]["alert"]["title"] == "T"
    assert body["type"] == "test"


def test_http_client_is_http2_without_env_proxy(monkeypatch):
    monkeypatch.setattr(apns, "_client", None)
    created = {}

    class _FakeHttpx:
        @staticmethod
        def Client(**kwargs):
            created.update(kwargs)
            return SimpleNamespace()

    monkeypatch.setitem(__import__("sys").modules, "httpx", _FakeHttpx)
    client = apns._http_client()
    assert apns._http_client() is client
    assert created["http2"] is True
    assert created["trust_env"] is False
    assert created["follow_redirects"] is False
    monkeypatch.setattr(apns, "_client", None)


def test_h2_is_installed():
    """httpx needs the h2 package for http2=True (pinned in requirements.lock)."""
    import h2  # noqa: F401
    import httpx

    httpx.Client(http2=True).close()  # raises ImportError without h2
