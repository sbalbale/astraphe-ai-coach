"""Unit tests for AstrapheTokenVerifier — the one place that decides whether a bearer
token is accepted, independent of any HTTP transport. Same style as backend/tests'
direct dependency tests (e.g. test_dependencies_direct.py tests get_current_athlete).

Tokens here are real ES256 JWTs signed with a throwaway key; the JWKS fetch is stubbed
to publish its public half, so the local signature/claims checks run for real."""
from __future__ import annotations

import base64
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec

from astraphe_mcp.auth import token_verifier as tv
from astraphe_mcp.auth.token_verifier import AstrapheTokenVerifier, verify_oauth_jwt_locally

KID = "test-kid"
_KEY = ec.generate_private_key(ec.SECP256R1())
_OTHER_KEY = ec.generate_private_key(ec.SECP256R1())


def _jwks_dict(key=_KEY, kid=KID) -> dict:
    jwk = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(key.public_key()))
    jwk.update({"kid": kid, "alg": "ES256", "use": "sig"})
    return {"keys": [jwk]}


def _claims(**over) -> dict:
    now = int(time.time())
    base = {
        "sub": "user-123",
        "aud": "authenticated",
        "role": "authenticated",
        "exp": now + 3600,
        "iat": now,
        "client_id": "claude-desktop",
    }
    base.update(over)
    return {k: v for k, v in base.items() if v is not None}


def _token(key=_KEY, kid=KID, alg="ES256", **over) -> str:
    return jwt.encode(_claims(**over), key, algorithm=alg, headers={"kid": kid})


def _unsigned(header: dict, claims: dict) -> str:
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    return f"{enc(header)}.{enc(claims)}.sig"


@pytest.fixture(autouse=True)
def jwks(monkeypatch):
    """Fresh JWKS cache per test whose fetch serves _KEY's public half (counted)."""
    cache = tv._JWKSCache("http://supabase.test/auth/v1/.well-known/jwks.json")
    calls = {"n": 0, "doc": _jwks_dict()}

    async def fake_fetch():
        calls["n"] += 1
        cache._attempted_at = time.monotonic()
        jwk_set = jwt.PyJWKSet.from_dict(calls["doc"])
        cache._keys = {k.key_id or "": k.key for k in jwk_set.keys}
        cache._fetched_at = time.monotonic()

    monkeypatch.setattr(cache, "_fetch", fake_fetch)
    monkeypatch.setattr(tv, "_jwks_cache", cache)
    return calls


def _gotrue_returns(user_id="user-123"):
    user = SimpleNamespace(id=user_id, app_metadata={}) if user_id else None
    return patch.object(AstrapheTokenVerifier, "_get_user", new=AsyncMock(return_value=SimpleNamespace(user=user)))


@pytest.mark.asyncio
async def test_verify_token_valid_returns_access_token():
    token = _token()
    with _gotrue_returns() as get_user:
        result = await AstrapheTokenVerifier().verify_token(token)

    assert result is not None
    assert result.token == token
    assert result.subject == "user-123"
    assert result.client_id == "claude-desktop"
    assert "astraphe:read" in result.scopes
    get_user.assert_awaited_once()


@pytest.mark.asyncio
async def test_verify_token_without_client_id_claim_is_rejected():
    """An ordinary app session token (no client_id claim) must not be accepted by MCP —
    and it's rejected locally, without a GoTrue round trip."""
    with _gotrue_returns() as get_user:
        result = await AstrapheTokenVerifier().verify_token(_token(client_id=None))

    assert result is None
    get_user.assert_not_awaited()


@pytest.mark.parametrize(
    "token",
    [
        "garbage",
        "",
        "a.b.c",
        # Forged: right shape and claims, wrong key.
        _token(key=_OTHER_KEY),
        # Unsigned / symmetric algorithms are never trusted locally.
        _unsigned({"alg": "none", "kid": KID}, _claims()),
        _unsigned({"alg": "HS256", "kid": KID}, _claims()),
        jwt.encode(_claims(), "secret-not-known-here", algorithm="HS256", headers={"kid": KID}),
        # Expired, wrong audience, wrong role, missing sub, empty client_id.
        _token(exp=int(time.time()) - 120),
        _token(aud="some-other-audience"),
        _token(role="anon"),
        _token(sub=None),
        _token(client_id=""),
    ],
)
@pytest.mark.asyncio
async def test_bad_tokens_are_rejected_without_calling_gotrue(token):
    with _gotrue_returns() as get_user:
        result = await AstrapheTokenVerifier().verify_token(token)

    assert result is None
    get_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_revoked_session_is_rejected_by_gotrue():
    """A validly signed token whose session GoTrue no longer knows (revoked grant)."""
    with _gotrue_returns(user_id=None):
        assert await AstrapheTokenVerifier().verify_token(_token()) is None


@pytest.mark.asyncio
async def test_gotrue_user_must_match_token_subject():
    with _gotrue_returns(user_id="someone-else"):
        assert await AstrapheTokenVerifier().verify_token(_token()) is None


@pytest.mark.asyncio
async def test_verify_token_gotrue_raises_returns_none():
    """A GoTrue error should fail closed, not raise out of verify_token."""
    with patch.object(AstrapheTokenVerifier, "_get_user", new=AsyncMock(side_effect=Exception("bad token"))):
        assert await AstrapheTokenVerifier().verify_token(_token()) is None


@pytest.mark.asyncio
async def test_jwks_is_fetched_once_and_unknown_kids_dont_refetch_each_time(jwks):
    assert await verify_oauth_jwt_locally(_token()) is not None
    assert await verify_oauth_jwt_locally(_token()) is not None
    assert jwks["n"] == 1

    # A flood of tokens with made-up kids triggers at most one refetch per minute.
    for i in range(20):
        assert await verify_oauth_jwt_locally(_token(kid=f"made-up-{i}")) is None
    assert jwks["n"] <= 2


@pytest.mark.asyncio
async def test_rotated_key_is_picked_up(jwks, monkeypatch):
    assert await verify_oauth_jwt_locally(_token()) is not None
    # Supabase rotates to a new key: the JWKS now publishes it under a new kid.
    jwks["doc"] = _jwks_dict(key=_OTHER_KEY, kid="new-kid")
    monkeypatch.setattr(tv._jwks_cache, "_attempted_at", float("-inf"))
    assert await verify_oauth_jwt_locally(_token(key=_OTHER_KEY, kid="new-kid")) is not None


@pytest.mark.asyncio
async def test_jwks_unreachable_fails_closed(monkeypatch):
    async def boom():
        tv._jwks_cache._attempted_at = time.monotonic()
        raise RuntimeError("network down")

    monkeypatch.setattr(tv._jwks_cache, "_fetch", boom)
    with _gotrue_returns() as get_user:
        assert await AstrapheTokenVerifier().verify_token(_token()) is None
    get_user.assert_not_awaited()


# --- scopes come from the token ---------------------------------------------------------------

@pytest.mark.parametrize(
    "scope, expected",
    [
        (None, ["openid", "astraphe:read"]),  # Supabase's tokens today carry no scope claim
        ("openid", ["openid", "astraphe:read"]),
        ("openid email profile", ["openid", "email", "profile", "astraphe:read"]),
        (["openid", "email"], ["openid", "email", "astraphe:read"]),
        ("email profile", ["email", "profile"]),
        ("", []),
        ("astraphe:read", []),  # the marker can't be self-granted; it follows openid
        ("openid astraphe:write offline_access", ["openid", "astraphe:read"]),  # not GoTrue scopes
        ("openid openid", ["openid", "astraphe:read"]),
        (42, []),
        (["openid", 1], []),
    ],
)
def test_token_scopes_follow_the_scope_claim(scope, expected):
    claims = {"sub": "u", "client_id": "c"}
    if scope is not None:
        claims["scope"] = scope
    assert tv.token_scopes(claims) == expected


@pytest.mark.asyncio
async def test_verify_token_uses_the_tokens_scope_claim():
    with _gotrue_returns():
        narrow = await AstrapheTokenVerifier().verify_token(_token(scope="email"))
        today = await AstrapheTokenVerifier().verify_token(_token())
    assert narrow is not None and narrow.scopes == ["email"]
    assert today is not None and today.scopes == ["openid", "astraphe:read"]
