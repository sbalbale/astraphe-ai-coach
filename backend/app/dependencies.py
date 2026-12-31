import asyncio
import base64
import json
import logging
import threading
from collections import OrderedDict
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Callable, TypeVar

from fastapi import Depends, HTTPException, Security
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from httpcore import RemoteProtocolError
from httpx import ConnectError, ReadTimeout, RemoteProtocolError as HttpxRemoteProtocolError
import httpx
from supabase import create_client, Client
from supabase.lib.client_options import SyncClientOptions
from app.config import settings
from app.core.log_config import bind as bind_log_context
from app.core.rate_limiter import RateLimiter

logger = logging.getLogger(__name__)

T = TypeVar("T")

_admin_db_client: Client | None = None
_TRANSIENT_DB_RETRIES = 3
_TRANSIENT_DB_BACKOFF_S = (0.25, 0.75, 1.5)

security = HTTPBearer()

# Per-tier default rate limits for AI endpoints (requests per minute / per hour).
# Individual users can be given overrides via app_metadata.rate_limit_rpm / rate_limit_rph.
# One coach turn makes several model calls, and the whole server shares one model
# budget (services/gemini_quota.py), so a single account must stay well below it.
TIER_DEFAULTS: dict[str, dict[str, int]] = {
    "free":    {"rpm": 5,  "rph": 20,  "rpd": 40},
    "trial":   {"rpm": 6,  "rph": 60,  "rpd": 150},
    "premium": {"rpm": 10, "rph": 150, "rpd": 400},
}

VALID_TIERS = frozenset(TIER_DEFAULTS.keys())

# Max seconds per Supabase auth/DB call (sync SDK runs in a thread pool).
SUPABASE_CALL_TIMEOUT_SECONDS = 10.0
# Backoff when PostgREST is reloading schema (PGRST002).
_PGRST002_RETRY_DELAYS = [1.0, 2.0, 3.0]


@dataclass
class UserConfig:
    """All admin-controlled per-user settings, read from app_metadata in one auth call."""
    user_id: str
    tier: str                  # free | trial | premium
    gemini_model: str          # model for coach chat
    gemini_analysis_model: str # model for analysis endpoints
    rate_limit_rpm: int        # AI requests per minute
    rate_limit_rph: int        # AI requests per hour
    # Never cached: False on a cache hit. Gate admin-only actions on
    # require_fresh_admin(), which asks GoTrue every time.
    is_admin: bool


_rate_limiter = RateLimiter()


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------

_shared_http: httpx.Client | None = None
_shared_http_lock = threading.Lock()


def _shared_httpx_client() -> httpx.Client:
    """
    One connection pool for every per-user client. Building a client otherwise made a
    new httpx.Client per sub-client, each loading the CA bundle (~150 ms apiece), so a
    cold request paid ~300 ms before doing anything. Safe to share: postgrest, auth,
    storage and functions send their headers (the user's JWT) per request and request
    absolute URLs; nothing may set headers or a base_url on this client itself.
    Settings match postgrest's own default client.
    """
    global _shared_http
    if _shared_http is None:
        with _shared_http_lock:
            if _shared_http is None:
                _shared_http = httpx.Client(timeout=120, follow_redirects=True, http2=True)
    return _shared_http


def get_db() -> Client:
    # A fresh client per user token (its JWT is set on its own postgrest headers, see
    # _with_auth_token); the HTTP connection pool underneath is shared.
    return create_client(
        settings.SUPABASE_URL,
        settings.SUPABASE_KEY,
        options=SyncClientOptions(httpx_client=_shared_httpx_client()),
    )


_admin_db_lock = threading.Lock()


def get_admin_db() -> Client:
    """Shared service-role client (safe to reuse across requests). Built once under a
    lock: worker threads (push, coach replies, the LLM pool) can reach a cold start at
    the same time."""
    global _admin_db_client
    client = _admin_db_client
    if client is not None:
        return client
    with _admin_db_lock:
        if _admin_db_client is None:
            client = create_client(
                settings.SUPABASE_URL,
                settings.SUPABASE_SERVICE_ROLE_KEY or settings.SUPABASE_KEY,
            )
            # Client.postgrest is created lazily on first access; build it here, under
            # the lock, so two threads' first queries don't each make one.
            try:
                client.postgrest
            except Exception:  # its first query will raise the same error, with context
                logger.debug("admin client: postgrest init deferred", exc_info=True)
            _admin_db_client = client
        return _admin_db_client


def _is_transient_db_error(exc: BaseException) -> bool:
    if isinstance(exc, (RemoteProtocolError, HttpxRemoteProtocolError, ConnectError, ReadTimeout)):
        return True
    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            "connectionterminated",
            "connection terminated",
            "server disconnected",
            "connection reset",
            "broken pipe",
            "eof occurred",
        )
    )


async def run_supabase_call(
    fn: Callable[[], T],
    *,
    timeout: float = SUPABASE_CALL_TIMEOUT_SECONDS,
    retries: int = _TRANSIENT_DB_RETRIES,
) -> T:
    """Run a blocking supabase call off the event loop with timeout and transient retries."""
    last_exc: BaseException | None = None
    for attempt in range(retries):
        try:
            return await asyncio.wait_for(asyncio.to_thread(fn), timeout=timeout)
        except asyncio.TimeoutError as e:
            logger.warning("supabase call timed out after %ss (%s)", timeout, getattr(fn, "__qualname__", "call"))
            raise HTTPException(
                status_code=503,
                detail="Database request timed out, please retry.",
            ) from e
        except Exception as e:
            last_exc = e
            if attempt < retries - 1 and _is_transient_db_error(e):
                logger.debug("supabase call: transient error (attempt %s), retrying: %r", attempt + 1, e)
                await asyncio.sleep(_TRANSIENT_DB_BACKOFF_S[min(attempt, len(_TRANSIENT_DB_BACKOFF_S) - 1)])
                continue
            break
    if last_exc and _is_transient_db_error(last_exc):
        logger.warning("supabase unavailable after %s attempts", retries, exc_info=last_exc)
        raise HTTPException(
            status_code=503,
            detail="Database temporarily unavailable, please retry.",
        ) from last_exc
    raise last_exc  # type: ignore[misc]

def _with_auth_token(db: Client, token: str) -> Client:
    # Sets the token on this client's own postgrest headers. Never on
    # postgrest.session: that's the HTTP client shared by every user's requests.
    db.postgrest.auth(token)
    return db

# Building a supabase client costs ~300 ms (fresh httpx clients, each loading the CA
# bundle), and every authenticated request built one. A client carries exactly one
# user's JWT, so it's reused for that same token only; tokens rotate about hourly, so
# the cache holds the recently active sessions and the oldest are dropped.
_USER_DB_CACHE_MAX = 256
_user_db_cache: "OrderedDict[str, Client]" = OrderedDict()
_user_db_lock = threading.Lock()


def _user_db_for_token(token: str) -> Client:
    with _user_db_lock:
        db = _user_db_cache.get(token)
        if db is not None:
            _user_db_cache.move_to_end(token)
            return db
    db = _with_auth_token(get_db(), token)
    with _user_db_lock:
        _user_db_cache[token] = db
        _user_db_cache.move_to_end(token)
        while len(_user_db_cache) > _USER_DB_CACHE_MAX:
            _user_db_cache.popitem(last=False)
    return db


async def get_user_db(credentials: HTTPAuthorizationCredentials = Security(security)) -> Client:
    # Connected AI app (MCP) tokens never get a DB client from this API, whatever the
    # route: they could otherwise read coach chats and memories through it.
    reject_third_party_oauth_token(credentials.credentials)
    return _user_db_for_token(credentials.credentials)


async def _run_supabase_call(fn, *args, timeout: float = SUPABASE_CALL_TIMEOUT_SECONDS):
    """Run a blocking supabase-py call off the event loop with a hard timeout."""
    return await run_supabase_call(lambda: fn(*args), timeout=timeout)


def _is_pgrst002(exc: BaseException) -> bool:
    return "PGRST002" in str(exc)


# ---------------------------------------------------------------------------
# Athlete identity
# ---------------------------------------------------------------------------

async def _auth_get_user(db: Client, token: str):
    return await _run_supabase_call(db.auth.get_user, token)


def unverified_jwt_claims(token: str) -> dict:
    """
    Decode a JWT payload WITHOUT verifying it. Only call this after GoTrue has
    verified the token (auth.get_user); it's for reading claims GoTrue doesn't
    surface on the user object, such as the OAuth `client_id`.
    """
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        data = json.loads(base64.urlsafe_b64decode(part))
        return data if isinstance(data, dict) else {}
    except Exception:  # expected: not a decodable JWT -> no claims
        return {}


# Local verification of Supabase user JWTs. Asking GoTrue (auth.get_user) on every
# request was ~50 ms, half of a typical request. Supabase signs user tokens with an
# asymmetric key (ES256 here) and publishes the public half at
# /auth/v1/.well-known/jwks.json, so the signature can be checked here, as supabase-js
# getClaims() does. Trade-off (Supabase's own): a token stays valid until it expires
# after sign-out (GOTRUE_JWT_EXP, default 1 h). A deleted account's token also still
# verifies here until it expires; what stops it is the athlete lookup, which finds no
# row once the cache entry for that user is gone (see _ATHLETE_ID_TTL_SEC). Anything not
# verified here goes to GoTrue as before, so a bad key or issuer config degrades to the
# old path instead of locking users out.
_LOCAL_JWT_ALGS = ("ES256", "RS256")
_jwks_client = None
_jwks_lock = threading.Lock()


def _jwks():
    global _jwks_client
    if _jwks_client is None:
        with _jwks_lock:
            if _jwks_client is None:
                from jwt import PyJWKClient

                _jwks_client = PyJWKClient(
                    f"{settings.SUPABASE_URL.rstrip('/')}/auth/v1/.well-known/jwks.json",
                    cache_keys=True,
                    lifespan=3600,
                    timeout=5,
                )
    return _jwks_client


def _expected_jwt_issuers() -> frozenset[str]:
    """
    Issuers accepted on locally verified tokens. Supabase Auth sets `iss` to its public
    API URL plus /auth/v1 (GOTRUE_JWT_ISSUER), which is SUPABASE_URL's, or
    SUPABASE_PUBLIC_URL's when the backend reaches Supabase at an internal address.
    """
    issuers = {
        f"{url.rstrip('/')}/auth/v1"
        for url in (settings.SUPABASE_URL, settings.SUPABASE_PUBLIC_URL)
        if url
    }
    if settings.SUPABASE_JWT_ISSUER:
        issuers.add(settings.SUPABASE_JWT_ISSUER.rstrip("/"))
    return frozenset(issuers)


_warned_issuers: set[str] = set()
_warned_issuers_lock = threading.Lock()  # verify_jwt_locally runs in worker threads


def verify_jwt_locally(token: str) -> dict | None:
    """
    The token's claims if its signature verifies against Supabase Auth's published
    public key and it's a live user token from our Supabase Auth (exp, aud, iss, role),
    else None (caller asks GoTrue). Never trusts symmetric or unsigned algorithms locally.
    """
    import jwt

    try:
        alg = jwt.get_unverified_header(token).get("alg")
        if alg not in _LOCAL_JWT_ALGS:
            return None
        key = _jwks().get_signing_key_from_jwt(token).key
        claims = jwt.decode(
            token,
            key,
            algorithms=[alg],
            audience="authenticated",
            options={"require": ["exp", "sub", "aud", "iss"]},
        )
    except Exception:  # expected: invalid/expired token or JWKS miss -> caller asks GoTrue
        logger.debug("auth: local JWT verification failed, falling back to GoTrue", exc_info=True)
        return None
    iss = str(claims.get("iss") or "").rstrip("/")
    if iss not in _expected_jwt_issuers():
        # Most likely a config mismatch (every request then pays the GoTrue round trip),
        # so say so once per issuer rather than at debug level.
        with _warned_issuers_lock:
            first = iss not in _warned_issuers and len(_warned_issuers) < 10
            if first:
                _warned_issuers.add(iss)
        if first:
            logger.warning(
                "auth: JWT issuer %r is not one of %s; verifying with GoTrue instead "
                "(set SUPABASE_JWT_ISSUER if this is the right issuer)",
                iss,
                sorted(_expected_jwt_issuers()),
            )
        return None
    if claims.get("role") != "authenticated" or not claims.get("sub"):
        return None
    return claims


def reject_third_party_oauth_token(token: str) -> None:
    """
    Tokens minted by Supabase's OAuth server for third-party (MCP) clients carry a
    `client_id` claim and are otherwise ordinary user JWTs. They're meant for the
    read-only MCP server, not this API, where they'd allow writes, account
    deletion and (for admins) admin routes.
    """
    if unverified_jwt_claims(token).get("client_id"):
        raise HTTPException(status_code=403, detail="Third-party app tokens can't be used with this API")


# The app and scripts match this detail (with status 403) to ask for the TOTP code.
ADMIN_MFA_REQUIRED_DETAIL = "Admin access requires multi-factor authentication. Verify your TOTP code and retry."


def session_has_mfa(claims: dict) -> bool:
    """
    True when the session behind these claims passed multi-factor authentication.
    Supabase Auth sets `aal` to "aal2" once a TOTP (or other second) factor is verified
    for the session; a password, magic link or OAuth sign-in alone is "aal1".
    """
    return claims.get("aal") == "aal2"


def require_admin_mfa(token: str) -> None:
    """
    For admin routes, after GoTrue has verified `token`: refuse an aal1 session with 403
    when ADMIN_REQUIRE_MFA is on (the default). Reading the claims unverified is safe only
    because GoTrue has already verified the token.
    """
    if not settings.ADMIN_REQUIRE_MFA:
        return
    if not session_has_mfa(unverified_jwt_claims(token)):
        raise HTTPException(status_code=403, detail=ADMIN_MFA_REQUIRED_DETAIL)


def _dev_auth_fallback_allowed() -> bool:
    """The TEST_ATHLETE_ID fallback only ever applies to a local Supabase in development."""
    url = (settings.SUPABASE_URL or "").lower()
    return (
        settings.APP_ENV == "development"
        and bool(settings.TEST_ATHLETE_ID)
        and url.startswith(("http://127.0.0.1", "http://localhost"))
    )


# user id -> athlete id never changes once the athlete row exists, and every request
# looked it up. Found ids are kept briefly (a miss isn't cached: onboarding creates
# the row moments later). The cache is per process: account deletion clears the entry
# in the process that served the delete (services/account_deletion.py), but the other
# replicas keep theirs until it expires. The short TTL bounds that window, in which a
# deleted account's still-unexpired token would resolve to its (now empty) athlete id.
_ATHLETE_ID_TTL_SEC = 60
_athlete_ids: dict[str, tuple[str, float]] = {}


async def _fetch_athlete_id_for_user(db: Client, user_id: str) -> str:
    import time

    hit = _athlete_ids.get(user_id)
    if hit is not None and hit[1] > time.monotonic():
        bind_log_context(athlete_id=hit[0], user_id=user_id)
        return hit[0]
    athlete_res = await _run_supabase_call(
        lambda: db.table("athletes").select("id").eq("user_id", user_id).execute()
    )
    logger.debug("auth: athlete lookup for user_id=%s returned %s rows", user_id, len(athlete_res.data or []))
    if not athlete_res.data:
        raise HTTPException(status_code=404, detail="Athlete profile not found")
    athlete_id = athlete_res.data[0]["id"]
    if len(_athlete_ids) > 10_000:
        _athlete_ids.clear()
    _athlete_ids[user_id] = (athlete_id, time.monotonic() + _ATHLETE_ID_TTL_SEC)
    bind_log_context(athlete_id=athlete_id, user_id=user_id)
    return athlete_id


async def get_current_user_email(
    credentials: HTTPAuthorizationCredentials = Security(security),
    db: Client = Depends(get_user_db),
) -> str | None:
    """Returns the authenticated user's email address, or None on failure."""
    try:
        user_res = await _auth_get_user(db, credentials.credentials)
        return getattr(user_res.user, "email", None)
    except HTTPException:  # expected: bad/expired token -> no email
        return None
    except Exception:
        logger.warning("auth: email lookup failed", exc_info=True)
        return None


async def get_current_athlete(
    credentials: HTTPAuthorizationCredentials = Security(security),
    db: Client = Depends(get_user_db),
) -> str:
    """Extracts athlete_id from Supabase JWT."""
    token = credentials.credentials
    last_exc: Exception | None = None
    for attempt, delay in enumerate([0.0] + _PGRST002_RETRY_DELAYS):
        if delay:
            await asyncio.sleep(delay)
        try:
            claims = await asyncio.to_thread(verify_jwt_locally, token)
            if claims is not None:
                user_id = claims["sub"]
            else:
                user = await _auth_get_user(db, token)
                user_id = user.user.id
            reject_third_party_oauth_token(token)
            return await _fetch_athlete_id_for_user(db, user_id)
        except HTTPException:
            raise
        except Exception as e:
            if _is_pgrst002(e) and attempt < len(_PGRST002_RETRY_DELAYS):
                logger.warning(
                    "Auth: PGRST002 schema cache miss (attempt %s), retrying in %ss…",
                    attempt + 1,
                    _PGRST002_RETRY_DELAYS[attempt],
                )
                last_exc = e
                continue
            last_exc = e
            break

    logger.warning("auth failed: %s", last_exc, exc_info=last_exc)
    if last_exc and _is_pgrst002(last_exc):
        raise HTTPException(
            status_code=503,
            detail="Database schema cache unavailable, please retry.",
        )
    if _dev_auth_fallback_allowed():
        logger.warning("auth: falling back to TEST_ATHLETE_ID=%s", settings.TEST_ATHLETE_ID)
        try:
            exists = await _run_supabase_call(
                lambda: db.table("athletes")
                .select("id")
                .eq("id", settings.TEST_ATHLETE_ID)
                .maybe_single()
                .execute()
            )
            if exists and exists.data and exists.data.get("id"):
                bind_log_context(athlete_id=settings.TEST_ATHLETE_ID)
                return settings.TEST_ATHLETE_ID
        except Exception:
            logger.warning("auth: TEST_ATHLETE_ID lookup failed", exc_info=True)
        raise HTTPException(
            status_code=401,
            detail="Invalid or stale auth token (local Supabase was likely reset). Please sign out and sign in again.",
        )
    raise HTTPException(status_code=401, detail="Invalid or missing token")


# ---------------------------------------------------------------------------
# Destructive account actions: live session + recent sign-in
# ---------------------------------------------------------------------------

# How long after signing in (password, emailed code, magic link) a session may still
# delete the account. The delete screen signs in again right before deleting.
REAUTH_MAX_AGE_SECONDS = 600
# The app matches this exact detail (with status 401) to ask the user to confirm again.
REAUTH_REQUIRED_DETAIL = "Confirm it's you again to continue."
# Leeway for a sign-in timestamp slightly ahead of this server's clock.
_REAUTH_CLOCK_SKEW_SECONDS = 60


def last_sign_in_timestamp(claims: dict) -> int | None:
    """
    When the session behind this token was last authenticated, from the JWT's `amr`
    entries (GoTrue keeps their timestamps across refreshes, unlike `iat`, which moves
    with every refresh). None when the token carries no usable entry.
    """
    stamps: list[int] = []
    amr = claims.get("amr")
    if isinstance(amr, list):
        for entry in amr:
            if isinstance(entry, dict):
                ts = entry.get("timestamp")
                if isinstance(ts, (int, float)) and not isinstance(ts, bool):
                    stamps.append(int(ts))
    return max(stamps) if stamps else None


def token_recently_signed_in(token: str | None) -> bool:
    """Whether a token the request has already verified (get_current_athlete) comes from
    a sign-in within REAUTH_MAX_AGE_SECONDS. False for a missing or unreadable token."""
    import time

    if not token:
        return False
    try:
        signed_in_at = last_sign_in_timestamp(unverified_jwt_claims(token))
    except Exception:  # noqa: BLE001
        return False
    now = time.time()
    return (
        signed_in_at is not None
        and now - signed_in_at <= REAUTH_MAX_AGE_SECONDS
        and signed_in_at - now <= _REAUTH_CLOCK_SKEW_SECONDS
    )


def bearer_token(request: Any) -> str | None:
    header = (getattr(request, "headers", None) or {}).get("authorization") or ""
    return header[7:].strip() if header.lower().startswith("bearer ") else None


async def get_recently_authenticated_user(
    credentials: HTTPAuthorizationCredentials = Security(security),
    db: Client = Depends(get_user_db),
) -> Any:
    """
    For destructive account routes (account deletion). Unlike get_current_athlete, the
    token is checked with GoTrue, so a signed-out or revoked session is refused at once
    instead of staying usable until it expires. The session must also have been signed
    in within REAUTH_MAX_AGE_SECONDS; otherwise 401 with REAUTH_REQUIRED_DETAIL, and the
    app asks for the password (or an emailed code) and retries with the fresh session.
    Returns the GoTrue user.
    """
    import time

    token = credentials.credentials
    try:
        res = await _auth_get_user(db, token)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        err = str(e).lower()
        if any(k in err for k in ("invalid", "expired", "unauthorized", "jwt", "token", "session", "not found", "forbidden")):
            raise HTTPException(status_code=401, detail="Invalid or expired token")
        logger.warning("recent-auth: auth lookup failed: %s", e, exc_info=True)
        raise HTTPException(status_code=503, detail="Couldn't check your account. Try again.")
    user = getattr(res, "user", None)
    if not user or not getattr(user, "id", None):
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    reject_third_party_oauth_token(token)
    # GoTrue has verified this token, so reading its claims unverified is safe.
    claims = unverified_jwt_claims(token)
    if claims.get("sub") != user.id:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    signed_in_at = last_sign_in_timestamp(claims)
    now = time.time()
    if (
        signed_in_at is None
        or now - signed_in_at > REAUTH_MAX_AGE_SECONDS
        or signed_in_at - now > _REAUTH_CLOCK_SKEW_SECONDS
    ):
        raise HTTPException(status_code=401, detail=REAUTH_REQUIRED_DETAIL)
    return user


# ---------------------------------------------------------------------------
# User config — all admin-controlled fields in a single auth.get_user() call
# ---------------------------------------------------------------------------

# Users whose expired trial this process has already written back as free.
_trial_expiry_written: set[str] = set()


def _apply_trial_expiry(tier: str, app_meta: dict, user: Any) -> str:
    """
    New accounts get a 14-day trial (app_metadata.trial_ends_at). Once it passes the
    account is free from the very next request; the downgrade is also written back to
    app_metadata and athletes.tier in the background so the app and admin views agree.
    """
    from app.services.tiers import effective_tier, persist_trial_expiry

    effective = effective_tier(tier, app_meta, getattr(user, "created_at", None))
    user_id = getattr(user, "id", None)
    if effective != tier and user_id and user_id not in _trial_expiry_written:
        _trial_expiry_written.add(user_id)
        from app.services.background import spawn as spawn_background

        async def _persist() -> None:
            try:
                await asyncio.to_thread(persist_trial_expiry, get_admin_db(), user_id)
            except Exception as e:  # noqa: BLE001 - retried by the next process/request
                _trial_expiry_written.discard(user_id)
                logger.warning("trial expiry write-back failed for user_id=%s: %s", user_id, e, exc_info=True)

        try:
            spawn_background(_persist())
        except RuntimeError:  # expected: no running loop
            _trial_expiry_written.discard(user_id)
    return effective


def _resolve_rate_limits(app_meta: dict, tier: str) -> tuple[int, int]:
    defaults = TIER_DEFAULTS.get(tier, TIER_DEFAULTS["free"])
    try:
        rpm = int(app_meta["rate_limit_rpm"]) if app_meta.get("rate_limit_rpm") is not None else defaults["rpm"]
    except (TypeError, ValueError):  # expected: bad override falls back to the tier default
        rpm = defaults["rpm"]
    try:
        rph = int(app_meta["rate_limit_rph"]) if app_meta.get("rate_limit_rph") is not None else defaults["rph"]
    except (TypeError, ValueError):  # expected: bad override falls back to the tier default
        rph = defaults["rph"]
    return max(1, rpm), max(1, rph)


# get_user_config asked GoTrue (auth.get_user, ~50 ms) on every request, chat polling
# included. What it reads (app_metadata, created_at) only changes through admin edits,
# trial starts, premium approvals and account deletion, which call
# invalidate_user_config, and the trial write-back, which is harmless to serve stale
# (the trial end is re-checked against the clock on every request). So those fields are
# kept briefly, per user and session: each session (JWT session_id) still gets its own
# GoTrue check, so a signed-out session isn't kept alive by another one, and stays
# usable for at most the TTL after sign-out.
#
# With Redis configured, Redis is the only copy, so an invalidation on one replica
# reaches the other: hash user_config:{uid}, field s:{session_id} -> the fields plus the
# version they were read under; user_config_ver:{uid} is bumped by every invalidation.
# The version is read before asking GoTrue, so a read that was in flight during an
# invalidation stores under the old version and is never served (no wall clocks
# involved). If Redis errors, GoTrue is asked. Without Redis, this process keeps the
# same shape, with a per-user generation counter in place of the version.
_USER_CONFIG_CACHE_MAX = 10_000
# Only what get_user_config reads is cached. is_admin is deliberately left out: an admin
# grant or revoke must take effect at once, and the cache (Redis, shared by every pod)
# must not hold privilege. Admin checks go through require_fresh_admin().
_USER_CONFIG_META_KEYS = (
    "tier",
    "trial_ends_at",
    "gemini_model",
    "gemini_analysis_model",
    "rate_limit_rpm",
    "rate_limit_rph",
)
_user_config_cache: dict[str, dict[str, tuple[dict, Any, int, float]]] = {}
# user id -> (generation, monotonic time of the last bump)
_user_config_gen: dict[str, tuple[int, float]] = {}
# An in-flight GoTrue read never outlives this, so older generation marks can go.
_USER_CONFIG_GEN_KEEP_SEC = 3600


def _user_config_cache_key(user_id: str) -> str:
    return f"user_config:{user_id}"


def _user_config_version_key(user_id: str) -> str:
    return f"user_config_ver:{user_id}"


def _user_config_ttl() -> int:
    try:
        return max(0, int(settings.USER_CONFIG_CACHE_TTL_SEC))
    except (TypeError, ValueError):  # expected: bad env value disables the cache
        return 0


def _cacheable_meta(app_meta: dict) -> dict:
    return {k: app_meta[k] for k in _USER_CONFIG_META_KEYS if k in app_meta}


async def _cached_auth_fields(user_id: str, session_id: str) -> tuple[tuple[dict, Any] | None, Any]:
    """
    ((app_metadata, created_at) or None, version). The version is what a GoTrue answer
    for this request is stored under; None means don't store it (Redis unreachable).
    """
    import time

    if _user_config_ttl() <= 0:
        return None, None
    from app.core.redis import get_redis

    r = get_redis()
    if r is None:
        gen = _user_config_gen.get(user_id, (0, 0.0))[0]
        entry = (_user_config_cache.get(user_id) or {}).get(session_id)
        if entry is None or entry[2] != gen or entry[3] <= time.monotonic():
            return None, gen
        return (entry[0], entry[1]), gen
    try:
        async with r.pipeline(transaction=False) as pipe:
            pipe.get(_user_config_version_key(user_id))
            pipe.hget(_user_config_cache_key(user_id), f"s:{session_id}")
            ver, raw = await pipe.execute()
    except Exception:  # noqa: BLE001 - Redis down: ask GoTrue (a process copy would miss other replicas' invalidations)
        logger.debug("user config cache: redis read failed", exc_info=True)
        return None, None
    version = str(ver or "0")
    if not raw:
        return None, version
    try:
        data = json.loads(raw)
        app_meta = data["app_metadata"]
        fresh = str(data["version"]) == version and float(data["expires_at"]) > time.time()
    except (ValueError, TypeError, KeyError):  # expected: malformed entry reads as a miss
        return None, version
    if not fresh or not isinstance(app_meta, dict):
        return None, version
    return (app_meta, data.get("created_at")), version


def _evict_user_config_entries() -> None:
    import time

    now = time.monotonic()
    for uid in list(_user_config_cache):
        sessions = _user_config_cache.get(uid) or {}
        for sid in [k for k, v in sessions.items() if v[3] <= now]:
            sessions.pop(sid, None)
        if not sessions:
            _user_config_cache.pop(uid, None)
    if len(_user_config_cache) >= _USER_CONFIG_CACHE_MAX:
        _user_config_cache.clear()
    if len(_user_config_gen) >= _USER_CONFIG_CACHE_MAX:
        cutoff = now - _USER_CONFIG_GEN_KEEP_SEC
        for uid in [k for k, v in _user_config_gen.items() if v[1] < cutoff]:
            _user_config_gen.pop(uid, None)


async def _store_auth_fields(
    user_id: str, session_id: str, app_meta: dict, created_at: Any, version: Any
) -> None:
    """Cache GoTrue's answer under the version read before GoTrue was asked."""
    import time

    ttl = _user_config_ttl()
    if ttl <= 0 or version is None:
        return
    if hasattr(created_at, "isoformat"):
        created_at = created_at.isoformat()
    elif created_at is not None and not isinstance(created_at, str):
        created_at = str(created_at)
    meta = _cacheable_meta(app_meta)
    from app.core.redis import get_redis

    r = get_redis()
    if r is None:
        if _user_config_gen.get(user_id, (0, 0.0))[0] != version:
            return  # invalidated while GoTrue was being asked
        if len(_user_config_cache) >= _USER_CONFIG_CACHE_MAX or len(_user_config_gen) >= _USER_CONFIG_CACHE_MAX:
            _evict_user_config_entries()
        _user_config_cache.setdefault(user_id, {})[session_id] = (meta, created_at, version, time.monotonic() + ttl)
        return
    try:
        payload = json.dumps(
            {"app_metadata": meta, "created_at": created_at, "version": version, "expires_at": time.time() + ttl},
            default=str,
        )
        key = _user_config_cache_key(user_id)
        async with r.pipeline(transaction=False) as pipe:
            pipe.hset(key, f"s:{session_id}", payload)
            pipe.expire(key, ttl)
            await pipe.execute()
    except Exception:  # noqa: BLE001 - the cache is best effort
        logger.debug("user config cache: redis write failed", exc_info=True)


async def invalidate_user_config(user_id: str) -> None:
    """Drop a user's cached config (after an admin edit) on every replica. Never raises."""
    import time

    gen = _user_config_gen.get(user_id, (0, 0.0))[0] + 1
    _user_config_gen[user_id] = (gen, time.monotonic())
    _user_config_cache.pop(user_id, None)
    from app.core.redis import get_redis

    r = get_redis()
    if r is None:
        return
    try:
        async with r.pipeline(transaction=True) as pipe:
            pipe.incr(_user_config_version_key(user_id))
            pipe.expire(_user_config_version_key(user_id), 86400)
            pipe.delete(_user_config_cache_key(user_id))
            await pipe.execute()
    except Exception:  # noqa: BLE001 - expires on its TTL instead
        logger.warning("user config cache invalidation failed for user_id=%s", user_id, exc_info=True)


def clear_user_config_cache() -> None:
    """This process's copy only (tests)."""
    _user_config_cache.clear()
    _user_config_gen.clear()


async def get_user_config(
    credentials: HTTPAuthorizationCredentials = Security(security),
    db: Client = Depends(get_user_db),
) -> UserConfig:
    """
    Single dependency that reads all admin-controlled fields from app_metadata.
    Source of truth is always app_metadata — user_metadata is never consulted
    for tier, model, or rate-limit values because users can write user_metadata
    themselves via the Supabase client SDK.
    """
    token = credentials.credentials
    fallback_model = (settings.GEMINI_MODEL or "").strip() or "gemini-3.5-flash-lite"
    fallback_analysis = (settings.GEMINI_ANALYSIS_MODEL or "").strip() or "gemini-3.1-flash-lite"

    try:
        # A locally verified token names its user, so the GoTrue fields can come from
        # the short-lived cache; anything else asks GoTrue, which also verifies it.
        cache_user_id = session_id = None
        if _user_config_ttl() > 0:
            claims = await asyncio.to_thread(verify_jwt_locally, token)
            if claims is not None and isinstance(claims.get("session_id"), str) and claims["session_id"]:
                cache_user_id, session_id = claims["sub"], claims["session_id"]
        cached, version = (
            await _cached_auth_fields(cache_user_id, session_id) if cache_user_id else (None, None)
        )
        if cached is not None:
            reject_third_party_oauth_token(token)
            app_meta, created_at = cached
            u = SimpleNamespace(id=cache_user_id, created_at=created_at)
        else:
            user_res = await _auth_get_user(db, token)
            reject_third_party_oauth_token(token)
            u = user_res.user
            app_meta = getattr(u, "app_metadata", None) or {}
            if cache_user_id and getattr(u, "id", None) == cache_user_id:
                await _store_auth_fields(
                    cache_user_id, session_id, app_meta, getattr(u, "created_at", None), version
                )

        tier_raw = str(app_meta.get("tier") or "free").strip().lower()
        tier = tier_raw if tier_raw in VALID_TIERS else "free"
        tier = _apply_trial_expiry(tier, app_meta, u)

        model_raw = app_meta.get("gemini_model")
        model = model_raw.strip() if isinstance(model_raw, str) and model_raw.strip() else fallback_model

        analysis_raw = app_meta.get("gemini_analysis_model")
        analysis_model = (
            analysis_raw.strip()
            if isinstance(analysis_raw, str) and analysis_raw.strip()
            else fallback_analysis
        )

        rpm, rph = _resolve_rate_limits(app_meta, tier)

        bind_log_context(user_id=u.id)
        return UserConfig(
            user_id=u.id,
            tier=tier,
            gemini_model=model,
            gemini_analysis_model=analysis_model,
            rate_limit_rpm=rpm,
            rate_limit_rph=rph,
            # Only trusted when read from GoTrue just now (never from the cache).
            is_admin=bool(cached is None and app_meta.get("is_admin", False)),
        )
    except HTTPException:
        raise
    except Exception as e:
        err_str = str(e).lower()
        is_auth_error = any(k in err_str for k in ("invalid", "expired", "unauthorized", "jwt", "token"))
        if is_auth_error:
            raise HTTPException(status_code=401, detail="Invalid or expired token")
        # Not falling back to "free": during a GoTrue blip that answered a premium user
        # with a spurious 403 "Premium membership required".
        logger.warning("get_user_config: auth lookup failed: %s", e, exc_info=True)
        raise HTTPException(status_code=503, detail="Couldn't check your account. Try again.")


ADMIN_REQUIRED_DETAIL = "Admin access required"


async def require_fresh_admin(token: str, db: Client) -> str:
    """
    Raise 403 unless GoTrue says, right now, that the token's user has
    app_metadata.is_admin. Never reads a cache, so a revoked admin loses access at once.
    Third-party (MCP) OAuth tokens never pass, even for an admin user. Returns the user id.
    """
    try:
        user_res = await _auth_get_user(db, token)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        # Same split as get_user_config: a bad token is 401, a GoTrue outage is a
        # retryable 503 (a 401 would make clients drop a valid session).
        err_str = str(e).lower()
        if any(k in err_str for k in ("invalid", "expired", "unauthorized", "jwt", "token")):
            raise HTTPException(status_code=401, detail="Invalid or expired token") from e
        logger.warning("fresh admin check: auth lookup failed: %s", type(e).__name__)
        raise HTTPException(status_code=503, detail="Couldn't check your account. Try again.") from e
    reject_third_party_oauth_token(token)
    u = getattr(user_res, "user", None)
    app_meta = (getattr(u, "app_metadata", None) or {}) if u is not None else {}
    if u is None or not app_meta.get("is_admin"):
        raise HTTPException(status_code=403, detail=ADMIN_REQUIRED_DETAIL)
    return u.id


# ---------------------------------------------------------------------------
# Rate limiting dependency
# ---------------------------------------------------------------------------

async def require_ai_rate_limit(
    athlete_id: str = Depends(get_current_athlete),
    config: UserConfig = Depends(get_user_config),
):
    """
    Enforces per-user sliding-window rate limits on AI endpoints.
    Limits come from app_metadata overrides or tier defaults.
    """
    await _rate_limiter.require(
        key=f"{athlete_id}:ai:minute",
        limit=config.rate_limit_rpm,
        window_seconds=60,
        detail=f"Rate limit exceeded: max {config.rate_limit_rpm} AI requests per minute.",
    )
    await _rate_limiter.require(
        key=f"{athlete_id}:ai:hour",
        limit=config.rate_limit_rph,
        window_seconds=3600,
        detail=f"Rate limit exceeded: max {config.rate_limit_rph} AI requests per hour.",
    )
    rpd = TIER_DEFAULTS.get(config.tier, TIER_DEFAULTS["free"])["rpd"]
    await _rate_limiter.require(
        key=f"{athlete_id}:ai:day",
        limit=max(rpd, config.rate_limit_rph),  # an admin rph override also lifts the daily cap
        window_seconds=86400,
        detail="Daily AI limit reached. It resets within 24 hours.",
    )


def action_rate_limit(name: str, limit: int, window_seconds: int, detail: str):
    """
    Per-athlete limit for expensive non-AI actions (provider backfills, reprocessing,
    third-party logins). Use as ``Depends(action_rate_limit(...))``.
    """

    async def _dep(athlete_id: str = Depends(get_current_athlete)) -> None:
        await _rate_limiter.require(
            key=f"{athlete_id}:{name}", limit=limit, window_seconds=window_seconds, detail=detail
        )

    return _dep


# ---------------------------------------------------------------------------
# Backward-compatible single-value helpers
# (used by analysis.py, plan.py — no changes needed in those routers)
# ---------------------------------------------------------------------------

async def get_current_user_tier(
    config: UserConfig = Depends(get_user_config),
) -> str:
    return config.tier

async def get_current_gemini_model(
    config: UserConfig = Depends(get_user_config),
) -> str:
    return config.gemini_model

async def get_current_gemini_analysis_model(
    config: UserConfig = Depends(get_user_config),
) -> str:
    return config.gemini_analysis_model


# ---------------------------------------------------------------------------
# Consents (athlete_consents; app/models/consent.py has the current versions)
# ---------------------------------------------------------------------------

async def get_consent_state(
    athlete_id: str = Depends(get_current_athlete),
    db: Client = Depends(get_admin_db),
):
    """The caller's date of birth and active consents. Read with the service role,
    scoped to the athlete id from the verified token (the gated routes don't all have a
    user client). Fails closed: if they can't be read, the request is refused (503)."""
    from app.services import consents as consent_service

    try:
        return await run_supabase_call(lambda: consent_service.load_consent_state(db, athlete_id))
    except HTTPException:
        raise
    except Exception:
        logger.warning("consents: state read failed athlete_id=%s", athlete_id, exc_info=True)
        raise HTTPException(status_code=503, detail="Couldn't check your account. Try again.")


def require_consents(kinds: tuple[str, ...] | None = None):
    """
    Refuse the request with 403 ``{"code": "consent_required", "missing": [...]}`` unless
    the caller has a date of birth (13+), the account consents (Terms, Privacy Policy, US
    residency), parental consent when aged 13-17, and every kind in ``kinds`` (all the
    required ones when None) at its current version. The app routes to its consent
    screen on that code. Use as ``Depends(require_consents(("health_data",)))``.
    """

    async def _dep(state=Depends(get_consent_state)) -> None:
        from app.services.consents import CONSENT_REQUIRED_CODE

        missing = state.missing(kinds)
        if missing:
            withdrawn_only = all(state.deliberately_withdrawn(k) for k in missing)
            raise HTTPException(
                status_code=403,
                detail={
                    "code": CONSENT_REQUIRED_CODE,
                    "missing": missing,
                    # Withdrawn in Privacy settings: the app doesn't block, it explains.
                    "withdrawn": withdrawn_only,
                    "message": (
                        "You turned this off in Privacy settings. Turn it back on there to use it."
                        if withdrawn_only
                        else "Review and accept the latest terms and permissions to continue."
                    ),
                },
            )

    return _dep


# Shared gates for the routers: the AI coach / AI analysis need both health-data and
# AI-processing consent; provider connect, sync and backfill need health-data consent.
require_ai_consents = require_consents(("health_data", "ai_processing"))
require_health_data_consent = require_consents(("health_data",))
