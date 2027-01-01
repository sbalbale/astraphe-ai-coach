"""Validates bearer tokens issued by Supabase Auth's OAuth Server (GoTrue).

Two steps, cheapest first:

1. Local: the JWT's signature against Supabase Auth's published public keys (JWKS), plus
   exp, aud=authenticated, role=authenticated, sub and a non-empty `client_id` claim.
   Junk, expired, app-session and forged tokens stop here without touching GoTrue.
2. GoTrue: `auth.get_user(token)`, the same primitive backend/app/dependencies.py uses.
   It confirms the session behind the token is still live, so revoking a connection
   takes effect before the token expires.

Requests carrying a bearer token are rate limited per IP before either step
(astraphe_mcp/asgi.py, BearerIPRateLimit), so a flood of bearers can't reach GoTrue.
See docs/MCP_SERVER.md ("Token verification").
"""
from __future__ import annotations

import asyncio
import logging
import time

import httpx
import jwt
from mcp.server.auth.provider import AccessToken, TokenVerifier
from supabase import create_client

from astraphe_mcp.config import settings

logger = logging.getLogger(__name__)

# Supabase signs user tokens with an asymmetric key (ES256 by default; RS256 possible).
# Symmetric HS256 can't be checked here (the MCP server never holds the JWT secret), and
# GoTrue's OAuth server needs an asymmetric key anyway (see docs/MCP_SERVER.md).
_ASYMMETRIC_ALGS = ("ES256", "RS256")
_CLOCK_SKEW_SECONDS = 10


class _JWKSCache:
    """Supabase Auth's public signing keys, fetched once an hour.

    An unknown `kid` triggers a refetch (key rotation), but at most once per
    `min_refresh_seconds`, so tokens with made-up kids can't turn into a JWKS request
    each. PyJWT's PyJWKClient refetches on every unknown kid, hence this class.
    """

    def __init__(self, url: str, ttl_seconds: float = 3600, min_refresh_seconds: float = 60):
        self._url = url
        self._ttl = ttl_seconds
        self._min_refresh = min_refresh_seconds
        self._keys: dict[str, object] = {}
        self._fetched_at = 0.0
        self._attempted_at = float("-inf")
        self._lock = asyncio.Lock()

    async def _fetch(self) -> None:
        self._attempted_at = time.monotonic()
        async with httpx.AsyncClient(timeout=5) as client:
            resp = await client.get(self._url)
            resp.raise_for_status()
            jwk_set = jwt.PyJWKSet.from_dict(resp.json())
        self._keys = {k.key_id or "": k.key for k in jwk_set.keys}
        self._fetched_at = time.monotonic()

    async def key_for(self, kid: str | None):
        kid = kid or ""
        async with self._lock:
            now = time.monotonic()
            stale = not self._keys or now - self._fetched_at > self._ttl
            unknown = kid not in self._keys and not (kid == "" and len(self._keys) == 1)
            if (stale or unknown) and now - self._attempted_at >= self._min_refresh:
                try:
                    await self._fetch()
                except Exception:
                    logger.warning("MCP: couldn't fetch Supabase JWKS", exc_info=True)
            if kid in self._keys:
                return self._keys[kid]
            if kid == "" and len(self._keys) == 1:
                return next(iter(self._keys.values()))
            return None


_jwks_cache: _JWKSCache | None = None


def _jwks() -> _JWKSCache:
    global _jwks_cache
    if _jwks_cache is None:
        _jwks_cache = _JWKSCache(f"{settings.SUPABASE_URL.rstrip('/')}/auth/v1/.well-known/jwks.json")
    return _jwks_cache


async def verify_oauth_jwt_locally(token: str) -> dict | None:
    """The token's claims if it's a validly signed, unexpired Supabase user JWT issued to
    an OAuth client (has `client_id`), else None. Never trusts symmetric or unsigned
    algorithms, and makes no network call except the throttled JWKS fetch."""
    try:
        header = jwt.get_unverified_header(token)
    except Exception:  # expected: not a JWT at all
        return None
    alg = header.get("alg")
    if alg not in _ASYMMETRIC_ALGS:
        return None
    key = await _jwks().key_for(header.get("kid"))
    if key is None:
        return None
    try:
        claims = jwt.decode(
            token,
            key,
            algorithms=[alg],
            audience="authenticated",
            leeway=_CLOCK_SKEW_SECONDS,
            options={"require": ["exp", "sub", "aud"]},
        )
    except Exception as e:  # expected: bad signature / expired / wrong audience
        logger.debug("MCP: local JWT decode rejected token: %s", type(e).__name__)
        return None
    if claims.get("role") != "authenticated" or not claims.get("sub"):
        return None
    # Supabase's OAuth server puts the client in a top-level `client_id` claim (absent for
    # ordinary app sessions, never in app_metadata). Required, so a normal app session
    # token can't be passed through to MCP.
    client_id = claims.get("client_id")
    if not isinstance(client_id, str) or not client_id:
        return None
    return claims


# What a token with no `scope` claim is treated as having. Supabase's OAuth server doesn't
# put one in the access tokens it issues today (its documented claims are sub, role, aud,
# client_id, session_id, aal, amr, ...), and the only scopes it supports are openid/
# profile/email/phone, of which the MCP's protected-resource metadata asks for "openid".
# So every token issued through the consent flow today carries exactly this grant.
_DEFAULT_SCOPES = ("openid",)
# App-level marker for "may use the read tools"; granted only alongside openid. Nothing
# enforces it yet; Phase 3 write tools need their own gate (GoTrue can't grant custom scopes).
_READ_MARKER = "astraphe:read"
# Scopes Supabase's OAuth server can grant. Anything else in a claim is dropped, so no
# token can carry an app-level scope (astraphe:*) a later gate might trust.
_GRANTABLE_SCOPES = frozenset({"openid", "profile", "email", "phone"})


def token_scopes(claims: dict) -> list[str]:
    """The scopes an AccessToken carries, from the token's own `scope` claim (an OAuth
    space-separated string, or a list of strings). No claim: the grant every Supabase
    OAuth token has today (see _DEFAULT_SCOPES). A claim of any other shape grants
    nothing, so the SDK's required_scopes check turns the token away."""
    raw = claims.get("scope", None)
    if raw is None:
        granted = list(_DEFAULT_SCOPES)
    elif isinstance(raw, str):
        granted = raw.split()
    elif isinstance(raw, list) and all(isinstance(x, str) for x in raw):
        granted = [x.strip() for x in raw if x.strip()]
    else:
        return []
    # Only scopes GoTrue can grant; the app-level marker follows openid.
    granted = list(dict.fromkeys(x for x in granted if x in _GRANTABLE_SCOPES))
    if "openid" in granted:
        granted.append(_READ_MARKER)
    return granted


class AstrapheTokenVerifier(TokenVerifier):
    """Verifies a Supabase-OAuth-Server-issued access token for the MCP resource server."""

    async def verify_token(self, token: str) -> AccessToken | None:
        claims = await self._verify_locally(token)
        if claims is None:
            logger.info("MCP token rejected locally (signature, expiry, audience or client_id)")
            return None

        # Unauthenticated client is fine here: auth.get_user(token) validates the token
        # itself; the client isn't used for any data access.
        db = create_client(settings.SUPABASE_URL, settings.SUPABASE_KEY)
        try:
            user_res = await self._get_user(db, token)
        except Exception:
            logger.info("MCP token verification failed", exc_info=True)
            return None

        user = getattr(user_res, "user", None)
        if user is None or str(user.id) != str(claims["sub"]):
            return None

        return AccessToken(
            token=token,
            client_id=claims["client_id"],
            scopes=token_scopes(claims),
            resource=str(settings.MCP_RESOURCE_URL),
            subject=user.id,
        )

    @staticmethod
    async def _verify_locally(token: str) -> dict | None:
        return await verify_oauth_jwt_locally(token)

    @staticmethod
    async def _get_user(db, token: str):
        from app.dependencies import run_supabase_call  # backend/app on PYTHONPATH, see docs/MCP_SERVER.md

        return await run_supabase_call(lambda: db.auth.get_user(token))
