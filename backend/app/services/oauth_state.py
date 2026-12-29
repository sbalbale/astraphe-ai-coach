"""
Signed, expiring, single-use OAuth `state` for provider connect flows (WHOOP, Strava).

The state used to be the raw athlete id, so anyone could craft an authorize link
that attached *their* provider account to someone else's athlete, or the victim's
provider account to the attacker's athlete (login CSRF). The state is now:

    base64url(json{a: athlete_id, p: provider, r: web_return, e: expiry, n: nonce}) "." base64url(hmac)

signed with a server secret. The callback verifies signature, provider and expiry,
then burns the nonce in Redis so a state can't be reused. In production a missing or
failing Redis makes the callback fail closed (``OAuthStateUnavailable``); in dev/test
it degrades to expiry-only replay protection.

The state alone doesn't prove that the person approving at the provider is the athlete
who started the flow: an attacker could start a connect, send the consent link to a
victim, and get the victim's provider account attached to the attacker's athlete. So
the callback no longer links anything. It exchanges the code, parks the tokens under
a one-time result code (``stash_pending_link``), and sends the browser back to the app
with that code. The app, signed in, calls ``POST /v1/sync/oauth/<provider>/complete``,
which links only when the caller is the athlete in the state (``take_pending_link``).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from dataclasses import dataclass

from app.config import settings
from app.core.redis import get_redis

logger = logging.getLogger(__name__)

STATE_TTL_SEC = 600


class OAuthStateError(Exception):
    """The state is missing, malformed, forged, expired, reused or for another provider."""


class OAuthStateUnavailable(Exception):
    """The single-use check can't run (no Redis in production): refuse rather than allow reuse."""


@dataclass(frozen=True)
class OAuthState:
    athlete_id: str
    provider: str
    web_return: str | None
    nonce: str


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _signing_key() -> bytes:
    secret = (
        settings.OAUTH_STATE_SECRET
        or settings.OAUTH_TOKEN_ENCRYPTION_KEY
        or settings.SUPABASE_SERVICE_ROLE_KEY
        or ""
    ).strip()
    if not secret:
        raise OAuthStateError("OAuth state signing secret is not configured")
    # Derive a purpose-specific key so the raw secret is never used directly as an HMAC key.
    return hmac.new(secret.encode("utf-8"), b"astraphe-oauth-state-v1", hashlib.sha256).digest()


def sign_state(athlete_id: str, provider: str, web_return: str | None = None, *, now: float | None = None) -> str:
    payload = {
        "a": athlete_id,
        "p": provider,
        "r": web_return,
        "e": int((now if now is not None else time.time()) + STATE_TTL_SEC),
        "n": secrets.token_urlsafe(16),
    }
    body = _b64e(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = _b64e(hmac.new(_signing_key(), body.encode("ascii"), hashlib.sha256).digest())
    return f"{body}.{sig}"


def verify_state(state: str | None, provider: str, *, now: float | None = None) -> OAuthState:
    if not state or "." not in state or len(state) > 2048:
        raise OAuthStateError("missing or malformed state")
    body, _, sig = state.rpartition(".")
    expected = _b64e(hmac.new(_signing_key(), body.encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expected):
        raise OAuthStateError("bad state signature")
    try:
        data = json.loads(_b64d(body))
    except Exception as exc:
        raise OAuthStateError("undecodable state") from exc
    if data.get("p") != provider:
        raise OAuthStateError("state was issued for another provider")
    if int(data.get("e") or 0) < (now if now is not None else time.time()):
        raise OAuthStateError("state expired")
    athlete_id = data.get("a")
    if not isinstance(athlete_id, str) or not athlete_id:
        raise OAuthStateError("state has no athlete")
    return OAuthState(athlete_id=athlete_id, provider=provider, web_return=data.get("r"), nonce=str(data.get("n") or ""))


async def consume_nonce(nonce: str) -> bool:
    """
    Mark the nonce used. Returns False if it was already used (or is empty).

    In production, when Redis is missing or erroring this raises
    ``OAuthStateUnavailable`` instead of letting a state be replayed. Outside
    production it degrades to allowing it: the 10-minute expiry still bounds replay.
    """
    if not nonce:
        return False
    redis = get_redis()
    if redis is None:
        return _nonce_check_unavailable("redis not configured")
    try:
        return bool(await redis.set(f"oauth_state_used:{nonce}", "1", nx=True, ex=STATE_TTL_SEC + 60))
    except Exception as exc:
        return _nonce_check_unavailable(f"redis error: {exc}")


def _nonce_check_unavailable(reason: str) -> bool:
    if settings.APP_ENV == "production":
        logger.error("oauth state nonce check unavailable, refusing callback (%s)", reason)
        raise OAuthStateUnavailable(reason)
    logger.warning("oauth state nonce check skipped outside production (%s)", reason)
    return True


# ---------------------------------------------------------------------------
# Pending provider links (callback -> authenticated /complete)
# ---------------------------------------------------------------------------

PENDING_LINK_TTL_SEC = 600
_pending_local: dict[str, tuple[float, str]] = {}


@dataclass(frozen=True)
class PendingLink:
    athlete_id: str
    provider: str
    data: dict


def _pending_key(code: str) -> str:
    return f"oauth_pending_link:{code}"


def _prune_pending_local(now: float) -> None:
    for code in [c for c, (exp, _) in _pending_local.items() if exp < now]:
        _pending_local.pop(code, None)


async def stash_pending_link(athlete_id: str, provider: str, data: dict) -> str:
    """
    Park freshly exchanged provider tokens until the athlete who started the flow
    confirms from the app. Returns the one-time result code for the redirect. Stored
    in Redis (shared by replicas) Fernet-encrypted like oauth_tokens, else in-process.
    """
    from app.services.token_crypto import encrypt_token

    code = secrets.token_urlsafe(32)
    blob = encrypt_token(json.dumps({"a": athlete_id, "p": provider, "d": data}, separators=(",", ":")))
    redis = get_redis()
    if redis is not None:
        try:
            await redis.set(_pending_key(code), blob, ex=PENDING_LINK_TTL_SEC)
            return code
        except Exception as exc:
            logger.warning("oauth pending link kept in-process (redis error): %s", exc)
    now = time.time()
    _prune_pending_local(now)
    _pending_local[code] = (now + PENDING_LINK_TTL_SEC, blob)
    return code


async def take_pending_link(code: str | None, provider: str) -> PendingLink:
    """Pop (one use) a pending link. Raises OAuthStateError if unknown, expired or for another provider."""
    from app.services.token_crypto import decrypt_token

    if not code or len(code) > 128:
        raise OAuthStateError("missing or malformed result code")
    blob = None
    redis = get_redis()
    if redis is not None:
        try:
            blob = await redis.getdel(_pending_key(code))
        except Exception as exc:
            logger.warning("oauth pending link lookup failed (redis error): %s", exc)
    now = time.time()
    local = _pending_local.pop(code, None)
    if blob is None and local is not None and local[0] >= now:
        blob = local[1]
    if not blob:
        raise OAuthStateError("unknown or expired result code")
    try:
        parsed = json.loads(decrypt_token(blob))
    except Exception as exc:
        raise OAuthStateError("unreadable pending link") from exc
    if parsed.get("p") != provider:
        raise OAuthStateError("result code was issued for another provider")
    athlete_id = parsed.get("a")
    data = parsed.get("d")
    if not isinstance(athlete_id, str) or not athlete_id or not isinstance(data, dict):
        raise OAuthStateError("malformed pending link")
    return PendingLink(athlete_id=athlete_id, provider=provider, data=data)
