"""Official Garmin Connect Developer Program: OAuth 2.0 PKCE connect and user lifecycle.

Protocol details are in Garmin's developer docs (private; developer portal). In short:

- The browser goes to ``GARMIN_OAUTH2_AUTHORIZE_URL`` with an S256 PKCE challenge and a
  signed state; Garmin redirects back with ``code`` and ``state``.
- The backend exchanges the code, and later the refresh token, at
  ``GARMIN_OAUTH2_TOKEN_URL``. A new refresh token comes back on every refresh, so the
  stored one is always replaced.
- User calls go to the partner gateway (``{GARMIN_API_BASE}/partner-gateway/rest/user/...``):
  ``id`` (stable across re-registrations; pushes carry it), ``permissions`` and
  ``DELETE registration``, which must be called when the user disconnects or deletes their
  account in our app.

Only auth and lifecycle live here. Data pushes are handled by ``garmin_official_ingest``.

Rows: ``oauth_tokens`` provider ``garmin`` with ``auth_method = 'oauth2'`` (the unofficial
``garminconnect`` session rows use ``auth_method = 'credential'``; see
``app/services/garmin.py``). Tokens are Fernet-encrypted with ``token_crypto``.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import secrets
import time
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

import httpx

from app.config import settings
from app.core.redis import get_redis
from app.services.token_crypto import decrypt_oauth_row, decrypt_token, encrypt_oauth_fields, encrypt_token

logger = logging.getLogger(__name__)

PROVIDER = "garmin"
AUTH_METHOD_OAUTH2 = "oauth2"
AUTH_METHOD_CREDENTIAL = "credential"

# Bump when the in-app consent text (mobile connections page) changes materially.
CONSENT_VERSION = "2027-01-01"

PERMISSION_ACTIVITY = "ACTIVITY_EXPORT"
PERMISSION_HEALTH = "HEALTH_EXPORT"
EXPORT_PERMISSIONS = frozenset({PERMISSION_ACTIVITY, PERMISSION_HEALTH})

PKCE_TTL_SEC = 600  # matches the signed OAuth state's lifetime
_REFRESH_SKEW_SEC = 15 * 60  # refresh well before the access token expires
_REFRESH_LOCK_SEC = 5 * 60
_DEFAULT_ACCESS_TTL_SEC = 86400  # fallback when a token response has no expires_in
_HTTP_TIMEOUT = 15.0
# Circuit breaker for the proactive refresh sweep: more refresh tokens than this looking
# revoked in one sweep is far more likely a configuration problem (rotated client secret,
# Garmin outage answering invalid_grant) than that many users leaving at once, so nobody
# is disconnected or purged in that sweep and an alert is logged instead.
MAX_REVOKED_PER_SWEEP = 3
# A rejection seen this long ago (and still rejected) is "confirmed": a later sweep whose
# breaker doesn't trip disconnects it. Confirmed rows still count toward the breaker, so a
# mass failure held back once can't turn into a mass disconnect a day later.
REVOKED_CONFIRM_AFTER = timedelta(hours=24)
# The refresh sweep runs on one replica at a time under this Redis lease (see
# refresh_expiring_tokens); long enough for a slow sweep, short enough to recover from a
# replica that died holding it.
SWEEP_LEASE_SEC = 30 * 60

_pending_verifiers: dict[str, tuple[float, str]] = {}


class GarminOfficialError(Exception):
    """A Garmin API call failed (network error, 5xx or unexpected response)."""


class GarminTokenRevoked(GarminOfficialError):
    """The token endpoint answered 400 ``invalid_grant``: the refresh token (or code) is
    no longer valid, i.e. the user's grant is gone. The only error that may lead to a
    disconnect + purge."""


class GarminAuthConfigError(GarminOfficialError):
    """The token endpoint refused us for a reason that is not about the user's grant:
    401 / ``invalid_client`` (wrong or rotated GARMIN_CONSUMER_SECRET), other 4xx. Never
    treated as revocation: nothing is purged, and it is logged loudly."""


class GarminAccessRefused(GarminOfficialError):
    """An API call answered 401/403 with our bearer token. The token may just be stale
    (refresh and retry), or the user may have turned sharing off; on its own it is never
    proof that the grant is gone."""


class GarminDeregistrationFailed(GarminOfficialError):
    """Garmin didn't confirm the DELETE registration; the connection is kept for a retry."""


class GarminPkceUnavailable(Exception):
    """The PKCE verifier can't be stored or found (no Redis in production, expired, reused)."""


def is_configured() -> bool:
    return bool((settings.GARMIN_CONSUMER_KEY or "").strip() and (settings.GARMIN_CONSUMER_SECRET or "").strip())


def redirect_uri() -> str:
    base = settings.APP_BASE_URL.strip().rstrip("/")
    return f"{base}{settings.API_PREFIX}/sync/oauth/garmin/callback"


def _partner_api(path: str) -> str:
    """User endpoints (id, permissions, registration) live on the partner gateway; data
    callbacks and backfill stay on the wellness API (garmin_official_ingest)."""
    return f"{settings.GARMIN_API_BASE.rstrip('/')}/partner-gateway/rest/{path.lstrip('/')}"


# ---------------------------------------------------------------------------
# PKCE
# ---------------------------------------------------------------------------


def new_code_verifier() -> str:
    """43-128 chars from [A-Za-z0-9-._~] (RFC 7636). token_urlsafe(64) gives 86."""
    return secrets.token_urlsafe(64)


def code_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _verifier_key(nonce: str) -> str:
    return f"garmin_pkce:{nonce}"


async def store_pkce(nonce: str, verifier: str, consented_at: str) -> None:
    """Keep the verifier (encrypted, with when the user accepted the consent) under the
    state's nonce until the callback. Redis is shared by replicas; in production a missing
    Redis refuses the connect rather than falling back to one replica's memory (the
    callback may land on the other)."""
    blob = encrypt_token(json.dumps({"v": verifier, "c": consented_at}, separators=(",", ":")))
    redis = get_redis()
    if redis is not None:
        try:
            await redis.set(_verifier_key(nonce), blob, ex=PKCE_TTL_SEC)
            return
        except Exception as exc:  # noqa: BLE001
            if settings.APP_ENV == "production":
                raise GarminPkceUnavailable(f"redis error: {type(exc).__name__}") from exc
            logger.warning("garmin pkce verifier kept in-process (redis error)")
    elif settings.APP_ENV == "production":
        raise GarminPkceUnavailable("redis not configured")
    now = time.time()
    for k in [k for k, (exp, _) in _pending_verifiers.items() if exp < now]:
        _pending_verifiers.pop(k, None)
    _pending_verifiers[nonce] = (now + PKCE_TTL_SEC, blob)


async def take_pkce(nonce: str) -> tuple[str, str]:
    """Pop (one use) the (verifier, consented_at) stored for this state's nonce."""
    if not nonce:
        raise GarminPkceUnavailable("missing nonce")
    blob = None
    redis = get_redis()
    if redis is not None:
        try:
            blob = await redis.getdel(_verifier_key(nonce))
        except Exception:  # noqa: BLE001
            logger.warning("garmin pkce verifier lookup failed (redis error)")
    local = _pending_verifiers.pop(nonce, None)
    if blob is None and local is not None and local[0] >= time.time():
        blob = local[1]
    if not blob:
        raise GarminPkceUnavailable("unknown or expired verifier")
    if isinstance(blob, bytes):
        blob = blob.decode("ascii")
    try:
        parsed = json.loads(decrypt_token(blob))
        return str(parsed["v"]), str(parsed["c"])
    except Exception as exc:  # noqa: BLE001
        raise GarminPkceUnavailable("unreadable verifier") from exc


def build_authorize_url(state: str, verifier: str) -> str:
    params = {
        "response_type": "code",
        "client_id": settings.GARMIN_CONSUMER_KEY or "",
        "code_challenge": code_challenge(verifier),
        "code_challenge_method": "S256",
        "redirect_uri": redirect_uri(),
        "state": state,
    }
    return f"{settings.GARMIN_OAUTH2_AUTHORIZE_URL}?{urllib.parse.urlencode(params)}"


# ---------------------------------------------------------------------------
# Garmin HTTP calls
# ---------------------------------------------------------------------------


async def _token_request(data: dict[str, str]) -> dict[str, Any]:
    form = {
        **data,
        "client_id": settings.GARMIN_CONSUMER_KEY or "",
        "client_secret": settings.GARMIN_CONSUMER_SECRET or "",
    }
    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
            resp = await client.post(
                settings.GARMIN_OAUTH2_TOKEN_URL,
                data=form,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
    except httpx.HTTPError as exc:
        raise GarminOfficialError(f"token request failed: {type(exc).__name__}") from exc
    if 400 <= resp.status_code < 500:
        # Never log the body: it can echo the code or token. Only the OAuth error code.
        error_code = _oauth_error_code(resp)
        if resp.status_code == 400 and error_code == "invalid_grant":
            raise GarminTokenRevoked("token endpoint returned invalid_grant")
        logger.error(
            "[garmin_official] token endpoint refused the client: HTTP %s error=%s "
            "(check GARMIN_CONSUMER_KEY / GARMIN_CONSUMER_SECRET and GARMIN_OAUTH2_TOKEN_URL)",
            resp.status_code, error_code or "-",
        )
        raise GarminAuthConfigError(f"token endpoint returned HTTP {resp.status_code} error={error_code or '-'}")
    if resp.status_code >= 300:
        raise GarminOfficialError(f"token endpoint returned HTTP {resp.status_code}")
    try:
        body = resp.json()
    except ValueError as exc:
        raise GarminOfficialError("token endpoint returned non-JSON") from exc
    if not isinstance(body, dict) or not body.get("access_token"):
        raise GarminOfficialError("token endpoint returned no access_token")
    return body


def _oauth_error_code(resp: httpx.Response) -> str | None:
    """The RFC 6749 ``error`` field of a token endpoint error body, if it has one."""
    try:
        body = resp.json()
    except ValueError:
        return None
    err = body.get("error") if isinstance(body, dict) else None
    return str(err).strip()[:64] if isinstance(err, str) and err.strip() else None


async def exchange_code(code: str, verifier: str) -> dict[str, Any]:
    return await _token_request(
        {
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": redirect_uri(),
        }
    )


async def refresh_tokens(refresh_token: str) -> dict[str, Any]:
    return await _token_request({"grant_type": "refresh_token", "refresh_token": refresh_token})


async def _api_get(access_token: str, path: str) -> Any:
    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
            resp = await client.get(_partner_api(path), headers={"Authorization": f"Bearer {access_token}"})
    except httpx.HTTPError as exc:
        raise GarminOfficialError(f"GET {path} failed: {type(exc).__name__}") from exc
    if resp.status_code in (401, 403):
        raise GarminAccessRefused(f"GET {path} returned HTTP {resp.status_code}")
    if resp.status_code >= 300:
        raise GarminOfficialError(f"GET {path} returned HTTP {resp.status_code}")
    try:
        return resp.json()
    except ValueError as exc:
        raise GarminOfficialError(f"GET {path} returned non-JSON") from exc


async def fetch_user_id(access_token: str) -> str:
    body = await _api_get(access_token, "user/id")
    user_id = body.get("userId") if isinstance(body, dict) else None
    if not user_id:
        raise GarminOfficialError("user/id returned no userId")
    return str(user_id)


def _normalize_permissions(raw: Any) -> list[str] | None:
    """Garmin's permission list, upper-cased and sorted. None when the body isn't a list
    of strings (or an object holding one): unknown, which is never read as "nothing
    granted" (that would purge everything)."""
    if isinstance(raw, dict):
        raw = raw.get("permissions", raw.get("userPermissions"))
    if not isinstance(raw, (list, tuple)) or not all(isinstance(p, str) for p in raw):
        return None
    return sorted({p.strip().upper() for p in raw if p.strip()})


async def fetch_permissions(access_token: str) -> list[str]:
    """Raises GarminOfficialError on an unexpected (even 2xx) body: callers treat the
    permissions as unknown and retry rather than purge."""
    permissions = _normalize_permissions(await _api_get(access_token, "user/permissions"))
    if permissions is None:
        raise GarminOfficialError("user/permissions returned an unexpected body")
    return permissions


async def delete_registration(access_token: str) -> bool:
    """DELETE the user's registration at Garmin. True on 2xx, or 404 (no registration).
    Raises GarminAccessRefused on 401/403: the token was refused, which can also mean it
    is merely stale, so callers refresh and retry (see ``deregister``) instead of assuming
    the registration is gone. False on other errors."""
    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
            resp = await client.delete(
                _partner_api("user/registration"), headers={"Authorization": f"Bearer {access_token}"}
            )
    except httpx.HTTPError as exc:
        logger.warning("garmin deregistration request failed: %s", type(exc).__name__)
        return False
    if resp.status_code < 300 or resp.status_code == 404:
        return True
    if resp.status_code in (401, 403):
        raise GarminAccessRefused(f"DELETE user/registration returned HTTP {resp.status_code}")
    logger.warning("garmin deregistration returned HTTP %s", resp.status_code)
    return False


def _in_seconds(value: Any) -> str | None:
    try:
        secs = int(value)
    except (TypeError, ValueError):
        return None
    return (datetime.now(timezone.utc) + timedelta(seconds=secs)).isoformat()


def token_fields(
    token_data: dict[str, Any],
    previous_refresh: str | None = None,
    previous_refresh_expires_at: str | None = None,
) -> dict[str, Any]:
    """oauth_tokens columns from a Garmin token response (plaintext; encrypt before writing).
    expires_at is never left NULL (the refresh sweep selects by it): a missing expires_in
    falls back to Garmin's documented 24 hours."""
    new_refresh = token_data.get("refresh_token")
    return {
        "access_token": token_data["access_token"],
        # Garmin rotates the refresh token on every refresh; keep the old one only if
        # (unexpectedly) none came back.
        "refresh_token": new_refresh or previous_refresh,
        "expires_at": _in_seconds(token_data.get("expires_in")) or _in_seconds(_DEFAULT_ACCESS_TTL_SEC),
        "refresh_expires_at": _in_seconds(token_data.get("refresh_token_expires_in"))
        or (None if new_refresh else previous_refresh_expires_at),
    }


# ---------------------------------------------------------------------------
# Stored connection
# ---------------------------------------------------------------------------

_ROW_COLUMNS = (
    "athlete_id,provider,auth_method,external_user_id,access_token,refresh_token,"
    "expires_at,refresh_expires_at,granted_permissions,device_model,consented_at,"
    "last_push_at,last_synced_on,connection_id"
)

# "Don't filter on the connection generation" (metadata writes that may land on any).
ANY_CONNECTION: Any = object()


def new_connection_id() -> str:
    """A fresh connection generation (oauth_tokens.connection_id), set on every official
    connect/reconnect. Destructive work reads it first and acts only while it still
    matches (compare-and-act), so a reconnect or an overlapping disconnect is never hit
    by work meant for an older connection."""
    return str(uuid.uuid4())


def match_connection(query: Any, connection_id: Any) -> Any:
    """Narrow a Garmin oauth_tokens query to one connection generation. None = a legacy
    row written before the column existed (``connection_id is null``)."""
    if connection_id is ANY_CONNECTION:
        return query
    if connection_id is None:
        return query.is_("connection_id", "null")
    return query.eq("connection_id", str(connection_id))


def _is_blanked(row: dict[str, Any]) -> bool:
    """Tokens cleared by ``disconnect``: the connection is being torn down (purge in
    progress or to be retried) and must not receive new data."""
    return not row.get("access_token") and not row.get("refresh_token")


def still_connected(
    db: Any, athlete_id: str, connection_id: str | None, permission: str | None = None
) -> bool:
    """For the ingest, right before it writes: True only while the athlete's official
    Garmin row still exists with this connection generation, isn't being disconnected
    (tokens blanked), and, when ``permission`` is given (ACTIVITY_EXPORT / HEALTH_EXPORT),
    still grants it (granted_permissions NULL = unknown = allowed). Sync; a failed read
    is False (don't write what may have to be purged)."""
    return connection_state(db, athlete_id, connection_id, permission) is True


def connection_state(
    db: Any, athlete_id: str, connection_id: Any, permission: str | None = None
) -> bool | None:
    """``still_connected`` with a third answer: None when the read failed. For the ingest's
    check right *after* a write, where False undoes the write (a failed read must not).
    ``connection_id`` may be ANY_CONNECTION: whichever connection the athlete has now."""
    if not athlete_id:
        return False
    try:
        q = (
            db.table("oauth_tokens")
            .select("access_token,refresh_token,granted_permissions,connection_id")
            .eq("athlete_id", athlete_id)
            .eq("provider", PROVIDER)
            .eq("auth_method", AUTH_METHOD_OAUTH2)
        )
        rows = getattr(match_connection(q, connection_id).limit(1).execute(), "data", None) or []
    except Exception:  # noqa: BLE001
        logger.warning("[garmin_official] connection check failed athlete_id=%s", athlete_id, exc_info=True)
        return None
    if not rows or _is_blanked(rows[0]):
        return False
    granted = rows[0].get("granted_permissions")
    if permission and granted is not None and permission not in granted:
        return False
    return True


def load_connection(db: Any, athlete_id: str) -> dict[str, Any] | None:
    """The athlete's Garmin row (decrypted), or None. Any auth_method."""
    res = (
        db.table("oauth_tokens")
        .select(_ROW_COLUMNS)
        .eq("athlete_id", athlete_id)
        .eq("provider", PROVIDER)
        .maybe_single()
        .execute()
    )
    row = getattr(res, "data", None) if res else None
    return decrypt_oauth_row(row) if row else None


def load_connection_by_garmin_user(db: Any, garmin_user_id: str) -> dict[str, Any] | None:
    """The official (oauth2) row for a Garmin API user id, or None. Includes
    ``connection_id`` (pass it to ``still_connected`` / ``disconnect``) and
    ``granted_permissions``."""
    if not garmin_user_id:
        return None
    res = (
        db.table("oauth_tokens")
        .select(_ROW_COLUMNS)
        .eq("provider", PROVIDER)
        .eq("external_user_id", str(garmin_user_id))
        .eq("auth_method", AUTH_METHOD_OAUTH2)
        .limit(1)
        .execute()
    )
    rows = getattr(res, "data", None) or []
    return decrypt_oauth_row(rows[0]) if rows else None


def _parse_ts(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _needs_refresh(row: dict[str, Any], skew_sec: int = _REFRESH_SKEW_SEC) -> bool:
    exp = _parse_ts(row.get("expires_at"))
    return exp is None or exp <= datetime.now(timezone.utc) + timedelta(seconds=skew_sec)


def _load_official_raw(db: Any, athlete_id: str) -> dict[str, Any] | None:
    """The athlete's official row as stored (tokens still encrypted), or None."""
    res = (
        db.table("oauth_tokens")
        .select(_ROW_COLUMNS)
        .eq("athlete_id", athlete_id)
        .eq("provider", PROVIDER)
        .eq("auth_method", AUTH_METHOD_OAUTH2)
        .limit(1)
        .execute()
    )
    rows = getattr(res, "data", None) or []
    return rows[0] if rows else None


async def _claim_and_refresh(db: Any, athlete_id: str, refresh_token: str) -> dict[str, Any] | None:
    """Refresh under the same atomic DB claim WHOOP uses (oauth_tokens.refresh_lock_expires_at),
    so two replicas never spend one rotating refresh token. The row is re-read after the
    claim: if another replica rotated the token since the caller read it, that newer
    token is returned instead of spending the stale one (Garmin would reject it, which
    looks exactly like a revoked grant). Returns the plaintext token fields, or None if
    another replica holds the claim.

    The new tokens are written only onto the same connection generation and stored
    refresh token that were refreshed (compare-and-swap): a reconnect or a disconnect
    (tokens blanked) while Garmin was answering is never overwritten; the result is
    dropped and None returned."""
    now = datetime.now(timezone.utc)
    claim = await asyncio.to_thread(
        db.table("oauth_tokens")
        .update({"refresh_lock_expires_at": (now + timedelta(seconds=_REFRESH_LOCK_SEC)).isoformat()})
        .eq("athlete_id", athlete_id)
        .eq("provider", PROVIDER)
        .eq("auth_method", AUTH_METHOD_OAUTH2)
        .lt("refresh_lock_expires_at", now.isoformat())
        .execute
    )
    if not getattr(claim, "data", None):
        return None
    release = {"refresh_lock_expires_at": now.isoformat()}
    generation: Any = ANY_CONNECTION

    async def _release() -> None:
        q = db.table("oauth_tokens").update(release).eq("athlete_id", athlete_id).eq("provider", PROVIDER)
        await asyncio.to_thread(match_connection(q, generation).execute)

    try:
        raw = await asyncio.to_thread(_load_official_raw, db, athlete_id)
    except Exception:
        await _release()
        raise
    current = decrypt_oauth_row(raw) if raw else None
    if not current or not current.get("refresh_token"):
        await _release()
        return None
    generation = current.get("connection_id")
    if current["refresh_token"] != refresh_token:
        await _release()
        return {k: current.get(k) for k in ("access_token", "refresh_token", "expires_at", "refresh_expires_at")}
    try:
        token_data = await refresh_tokens(refresh_token)
    except Exception:
        await _release()
        raise
    fields = token_fields(token_data, refresh_token, current.get("refresh_expires_at"))
    write = (
        db.table("oauth_tokens")
        .update({**encrypt_oauth_fields(dict(fields)), **release, "revoked_seen_at": None})
        .eq("athlete_id", athlete_id)
        .eq("provider", PROVIDER)
        .eq("auth_method", AUTH_METHOD_OAUTH2)
        .eq("refresh_token", raw["refresh_token"])
    )
    res = await asyncio.to_thread(match_connection(write, generation).execute)
    if not getattr(res, "data", None):
        logger.info(
            "[garmin_official] connection changed during a token refresh; refreshed tokens dropped athlete_id=%s",
            athlete_id,
        )
        return None
    return fields


async def get_valid_access_token(db: Any, athlete_id: str, row: dict[str, Any] | None = None) -> str | None:
    """A usable bearer token for the athlete's official Garmin connection, refreshing it if
    it expires soon. None when not connected (officially) or another replica is mid-refresh.
    Raises GarminTokenRevoked when Garmin rejects the refresh token."""
    if row is None:
        row = await asyncio.to_thread(load_connection, db, athlete_id)
    if not row or row.get("auth_method") != AUTH_METHOD_OAUTH2:
        return None
    if row.get("access_token") and not _needs_refresh(row):
        return row["access_token"]
    if not row.get("refresh_token"):
        token = row.get("access_token")
        return token if token and not _needs_refresh(row, 0) else None
    fields = await _claim_and_refresh(db, athlete_id, row["refresh_token"])
    if fields is None:
        # Another replica is refreshing; its result lands in the row shortly.
        await asyncio.sleep(1.0)
        fresh = await asyncio.to_thread(load_connection, db, athlete_id)
        if fresh and fresh.get("access_token") and not _needs_refresh(fresh, 0):
            return fresh["access_token"]
        return None
    return fields["access_token"]


async def _force_refresh(db: Any, athlete_id: str, refused_token: str) -> str | None:
    """A different access token than the one Garmin just refused: one another replica
    already rotated in, else a forced refresh. None if neither is available."""
    row = await asyncio.to_thread(load_connection, db, athlete_id)
    if not row or not row.get("refresh_token"):
        return None
    if row.get("access_token") and row["access_token"] != refused_token and not _needs_refresh(row, 0):
        return row["access_token"]
    fields = await _claim_and_refresh(db, athlete_id, row["refresh_token"])
    if fields and fields.get("access_token") and fields["access_token"] != refused_token:
        return fields["access_token"]
    return None


async def deregister(db: Any, athlete_id: str, row: dict[str, Any] | None = None) -> bool:
    """DELETE the athlete's Garmin registration. True once Garmin confirms it, or when
    the token endpoint answers ``invalid_grant`` for our refresh token (the grant is
    already gone). A refused access token is refreshed and the DELETE retried once. A
    client/config error at the token endpoint is False (retry later), never "gone"."""
    try:
        token = await get_valid_access_token(db, athlete_id, row)
    except GarminTokenRevoked:
        return True
    except Exception:  # noqa: BLE001
        logger.warning("[garmin_official] token refresh before deregistration failed", exc_info=True)
        return False
    if not token:
        return False
    try:
        return await delete_registration(token)
    except GarminAccessRefused:
        refused = token
    try:
        token = await _force_refresh(db, athlete_id, refused)
    except GarminTokenRevoked:
        return True
    except Exception:  # noqa: BLE001
        logger.warning("[garmin_official] forced refresh before deregistration retry failed", exc_info=True)
        return False
    if not token:
        return False
    try:
        return await delete_registration(token)
    except GarminAccessRefused:
        logger.warning("[garmin_official] deregistration refused with a freshly refreshed token")
        return False


def _sweep_lease_key() -> str:
    return f"garmin_refresh_sweep:{settings.APP_ENV}"


_LEASE_RELEASE_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"
)
_LEASE_RENEW_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('expire', KEYS[1], ARGV[2]) else return 0 end"
)


async def _take_sweep_lease() -> tuple[str, str | None]:
    """One replica at a time runs the refresh sweep, so the circuit breaker counts every
    rejection of a sweep in one place (split across replicas, four rejections would be
    2 + 2 and never reach the limit). Returns ("owner", token), ("busy", None) when
    another replica holds the lease, or ("unavailable", None) without Redis."""
    redis = get_redis()
    if redis is None:
        return "unavailable", None
    token = uuid.uuid4().hex
    try:
        if await redis.set(_sweep_lease_key(), token, nx=True, ex=SWEEP_LEASE_SEC):
            return "owner", token
        return "busy", None
    except Exception:  # noqa: BLE001
        logger.warning("[garmin_official] refresh sweep lease unavailable (redis error)", exc_info=True)
        return "unavailable", None


async def _sweep_lease_call(script: str, token: str | None, *args: Any) -> bool:
    """Run a compare-token lease script (renew / release). False on any failure."""
    redis = get_redis()
    if redis is None or token is None:
        return False
    try:
        return bool(await redis.eval(script, 1, _sweep_lease_key(), token, *args))
    except Exception:  # noqa: BLE001
        logger.warning("[garmin_official] refresh sweep lease call failed", exc_info=True)
        return False


async def refresh_expiring_tokens(db: Any) -> int:
    """Proactive sweep (token_refresh loop): refresh official Garmin tokens that expire
    within the hour. Garmin only pushes to us, so nothing else would use the refresh
    token, and once it expired there would be no way to call DELETE registration when
    the user disconnects. Returns how many were refreshed.

    Only ``invalid_grant`` counts as a revoked grant. The first rejection stamps
    ``revoked_seen_at``. Rejections disconnect unless more than MAX_REVOKED_PER_SWEEP
    rows are rejected in one sweep, counting new, waiting and confirmed rejections
    (circuit breaker: nobody is disconnected and a CRITICAL alert is logged, every sweep,
    until someone looks). Below the limit new rejections disconnect at once and a row
    first rejected at least REVOKED_CONFIRM_AFTER ago (held back by an earlier trip) is
    disconnected too. A client/config error (401,
    ``invalid_client``) stops the sweep: every other refresh would fail the same way.

    The sweep runs on one replica at a time (Redis lease), so the breaker sees the whole
    sweep. Without the shared lease (no Redis, Redis error, lease lost mid-sweep) tokens
    are still refreshed but nobody is disconnected in that sweep (fail safe); rejections
    are stamped and handled by a later sweep that holds the lease."""
    lease_state, lease = await _take_sweep_lease()
    if lease_state == "busy":
        return 0
    try:
        return await _refresh_sweep(db, may_disconnect=lease_state == "owner", lease=lease)
    finally:
        if lease is not None:
            await _sweep_lease_call(_LEASE_RELEASE_LUA, lease)


async def _refresh_sweep(db: Any, *, may_disconnect: bool, lease: str | None) -> int:
    now = datetime.now(timezone.utc)
    cutoff = (now + timedelta(hours=1)).isoformat()
    try:
        res = await asyncio.to_thread(
            db.table("oauth_tokens")
            .select("athlete_id,refresh_token,expires_at,revoked_seen_at,connection_id")
            .eq("provider", PROVIDER)
            .eq("auth_method", AUTH_METHOD_OAUTH2)
            .not_.is_("refresh_token", "null")
            .lte("expires_at", cutoff)
            .execute
        )
    except Exception:  # noqa: BLE001
        logger.warning("[garmin_official] couldn't query expiring tokens", exc_info=True)
        return 0
    done = 0
    fresh: list[tuple[str, str, Any]] = []
    confirmed: list[tuple[str, str, Any]] = []
    waiting = 0  # rejected before, not yet confirmed
    for raw in getattr(res, "data", None) or []:
        row = decrypt_oauth_row(raw) or {}
        athlete_id, refresh_token = row.get("athlete_id"), row.get("refresh_token")
        if not athlete_id or not refresh_token:
            continue
        generation = row.get("connection_id")
        try:
            if await _claim_and_refresh(db, athlete_id, refresh_token):
                done += 1
        except GarminTokenRevoked:
            seen = _parse_ts(row.get("revoked_seen_at"))
            if seen is None:
                fresh.append((athlete_id, refresh_token, generation))
            elif seen <= now - REVOKED_CONFIRM_AFTER:
                confirmed.append((athlete_id, refresh_token, generation))
            else:
                waiting += 1  # seen recently; wait until it's confirmed
        except GarminAuthConfigError:
            logger.error(
                "[garmin_official] refresh sweep stopped: Garmin refused our client credentials; "
                "no connection was changed"
            )
            return done
        except Exception:  # noqa: BLE001
            logger.warning("[garmin_official] refresh failed athlete_id=%s", athlete_id, exc_info=True)
    for athlete_id, _, generation in fresh:
        try:
            q = (
                db.table("oauth_tokens")
                .update({"revoked_seen_at": now.isoformat()})
                .eq("athlete_id", athlete_id)
                .eq("provider", PROVIDER)
                .eq("auth_method", AUTH_METHOD_OAUTH2)
            )
            await asyncio.to_thread(match_connection(q, generation).execute)
        except Exception:  # noqa: BLE001
            logger.warning("[garmin_official] couldn't stamp revoked_seen_at", exc_info=True)
    if not fresh and not confirmed:
        return done
    # The breaker counts every row currently rejected (new, waiting and confirmed), not
    # only the new ones: a mass failure that the breaker held back becomes "confirmed" a
    # day later, and counting only new rejections would then disconnect everyone.
    pending = len(fresh) + waiting + len(confirmed)
    if pending > MAX_REVOKED_PER_SWEEP:
        logger.critical(
            "[garmin_official] %d Garmin refresh tokens are rejected (invalid_grant) in this sweep "
            "(%d new, %d confirmed; limit %d); disconnecting none. Check the Garmin client credentials "
            "and token URL; if the grants really are gone, disconnect those users by hand.",
            pending, len(fresh), len(confirmed), MAX_REVOKED_PER_SWEEP,
        )
        return done
    if not may_disconnect:
        logger.error(
            "[garmin_official] %d Garmin refresh token(s) rejected but the shared sweep lease (Redis) is "
            "unavailable; disconnecting none this sweep.",
            len(fresh) + len(confirmed),
        )
        return done
    # Still the only sweeper? (The lease may have expired during a slow sweep and another
    # replica started one whose count we can't see.)
    if not await _sweep_lease_call(_LEASE_RENEW_LUA, lease, SWEEP_LEASE_SEC):
        logger.error("[garmin_official] refresh sweep lease lost; disconnecting none this sweep")
        return done
    for athlete_id, refresh_token, generation in (*fresh, *confirmed):
        # The grant is gone (deregistered at Garmin without us hearing about it), unless
        # another replica rotated the token, or the user reconnected, after we read it.
        current = await asyncio.to_thread(load_connection, db, athlete_id)
        if (
            not current
            or current.get("refresh_token") != refresh_token
            or current.get("connection_id") != generation
        ):
            continue
        logger.warning("[garmin_official] refresh token rejected (invalid_grant); disconnecting athlete_id=%s", athlete_id)
        try:
            await disconnect(db, athlete_id, call_garmin=False, reason="refresh_revoked", connection_id=generation)
        except Exception:  # noqa: BLE001
            logger.warning("[garmin_official] disconnect after revoked refresh failed", exc_info=True)
    return done


def link_row(athlete_id: str, data: dict[str, Any]) -> dict[str, Any]:
    """The oauth_tokens upsert payload for a freshly completed connect (encrypted)."""
    row = {
        "athlete_id": athlete_id,
        "provider": PROVIDER,
        "auth_method": AUTH_METHOD_OAUTH2,
        "external_user_id": data["garmin_user_id"],
        "access_token": data["access_token"],
        "refresh_token": data.get("refresh_token"),
        "expires_at": data.get("expires_at"),
        "refresh_expires_at": data.get("refresh_expires_at"),
        # None = unknown (the read failed at connect), not "nothing granted".
        "granted_permissions": list(data["permissions"]) if data.get("permissions") is not None else None,
        "consented_at": data.get("consented_at"),
        "consent_version": data.get("consent_version"),
        # A reconnect starts without a known device until the next push.
        "device_model": None,
        "last_push_at": None,
        # Replacing a credential row: clear its poll cursor and any poll lock it held, so
        # the first refresh isn't blocked by a lock the (now dead) poll took.
        "last_synced_on": None,
        "refresh_lock_expires_at": "1970-01-01T00:00:00+00:00",
        "revoked_seen_at": None,
        # A new generation on every connect/reconnect: work read against the previous
        # connection (in-flight refresh, queued lifecycle job, ingest batch) no longer
        # matches and leaves this one alone.
        "connection_id": new_connection_id(),
    }
    return encrypt_oauth_fields(row)


def clean_device_name(device_name: Any) -> str | None:
    """A device model for "Garmin [device]" attribution, or None. Garmin reports
    ``unknown`` for manually entered activities; that is treated as no device."""
    if not isinstance(device_name, str):
        return None
    name = device_name.strip()[:80]
    if not name or name.lower() == "unknown":
        return None
    return name


def record_device_model(
    db: Any, garmin_user_id: str, device_name: str | None, *, connection_id: Any = ANY_CONNECTION
) -> None:
    """For the push ingest: remember the reporting device ("Forerunner 965") so the app
    can show "Garmin Forerunner 965" next to Garmin data (Garmin brand guidelines).
    ``connection_id``: only on that connection generation."""
    name = clean_device_name(device_name)
    if not garmin_user_id or not name:
        return
    q = db.table("oauth_tokens").update({"device_model": name}).eq("provider", PROVIDER).eq(
        "external_user_id", str(garmin_user_id)
    ).eq("auth_method", AUTH_METHOD_OAUTH2)
    match_connection(q, connection_id).execute()


def mark_push_received(db: Any, athlete_id: str, *, connection_id: Any = ANY_CONNECTION) -> None:
    """For the push ingest: stamp when the last official push/ping for this athlete was
    processed (``oauth_tokens.last_push_at``). Best effort, never raises.
    ``connection_id``: only on that connection generation."""
    if not athlete_id:
        return
    try:
        q = db.table("oauth_tokens").update({"last_push_at": datetime.now(timezone.utc).isoformat()}).eq(
            "athlete_id", athlete_id
        ).eq("provider", PROVIDER).eq("auth_method", AUTH_METHOD_OAUTH2)
        match_connection(q, connection_id).execute()
    except Exception:  # noqa: BLE001
        logger.warning("[garmin_official] last_push_at stamp failed athlete_id=%s", athlete_id, exc_info=True)


# ---------------------------------------------------------------------------
# Purge Garmin-sourced data
# ---------------------------------------------------------------------------

_HEALTH_SOURCE_TABLES = ("sleep_periods", "sleep_stage_segments", "heart_rate_series", "weigh_ins")
# Set by the official ingest on every row it writes (migration 20270101200000).
API_MARKER = "via_garmin_api"
_BIO_PAGE = 500


def _since(value: Any) -> datetime | None:
    """When the official connection started (oauth_tokens.consented_at), or None when
    unknown. Rows written after it can only have come through the API."""
    return _parse_ts(value)


def _from_api(row: dict[str, Any], since: datetime | None, *, marker_only: bool = False) -> bool:
    """Did this row (possibly) come through the official API? Marked by the ingest, or
    created since the official connection started (exact timestamps, so a credential
    sync the morning of a 7 PM connect is still credential-era). ``marker_only``
    (daily biometrics: one row per day, updated in place, so its created_at says nothing
    about who wrote today's values): only the marker counts. With no known start, every
    Garmin row counts (the conservative reading of Garmin's deletion requirement)."""
    if since is None or row.get(API_MARKER):
        return True
    if marker_only:
        return False
    created = _parse_ts(row.get("created_at"))
    return created is None or created >= since


def _purge_activities(
    db: Any, athlete_id: str, since: datetime | None, workout_ids: list[str] | None = None
) -> int:
    """Garmin's contribution to workouts that came through the API. provider_purge does
    the work: a Garmin-only workout is deleted (stream blob too); a workout merged with
    Strava/WHOOP/... loses Garmin's ids and, where Garmin was the primary source, the
    metrics it supplied. Credential-era workouts the API never touched are kept.
    ``workout_ids``: only these workouts."""
    from app.services import provider_purge

    report = provider_purge.ProviderPurgeReport(provider=PROVIDER)
    provider_purge.purge_provider_workouts(
        db, athlete_id, PROVIDER, report,
        row_filter=lambda row: _from_api(row, since),
        extra_columns=f"created_at, {API_MARKER}",
        workout_ids=workout_ids,
    )
    return report.workouts_deleted + report.workouts_stripped


def _delete_api_rows(
    db: Any, table: str, athlete_id: str, since: datetime | None, dates: list[str] | None = None
) -> int:
    def base() -> Any:
        q = db.table(table).delete().eq("athlete_id", athlete_id).eq("source", PROVIDER)
        return q.in_("date", dates) if dates is not None else q

    if since is None:
        return len(getattr(base().execute(), "data", None) or [])
    removed = len(getattr(base().eq(API_MARKER, True).execute(), "data", None) or [])
    removed += len(getattr(base().gte("created_at", since.isoformat()).execute(), "data", None) or [])
    return removed


def _purge_health(
    db: Any, athlete_id: str, since: datetime | None, dates: list[str] | None = None
) -> int:
    """``dates`` (ISO days): only rows of those days."""
    from app.services import provider_purge

    removed = 0
    # Errors propagate: disconnect() keeps the token row until the purge succeeds, so a
    # retry (the user, or Garmin redelivering the notification) finishes the job.
    for table in _HEALTH_SOURCE_TABLES:
        removed += _delete_api_rows(db, table, athlete_id, since, dates)
    # Daily biometrics are merged across sources; metric_sources says which value came
    # from where. provider_purge.strip_biometrics_row clears Garmin's values and the scores
    # computed from them, and says when nothing measured is left (delete the row).
    cols = "id, date, hrv_source, metric_sources, " + API_MARKER + ", " + ", ".join(provider_purge._BIO_FIELDS)
    # Paged by id: PostgREST caps one response (max_rows), and years of daily rows exceed it.
    last_id: str | None = None
    while True:
        q = db.table("biometrics").select(cols).eq("athlete_id", athlete_id)
        if dates is not None:
            q = q.in_("date", dates)
        if last_id is not None:
            q = q.gt("id", last_id)
        rows = getattr(q.order("id").limit(_BIO_PAGE).execute(), "data", None) or []
        for row in rows:
            if not _from_api(row, since, marker_only=True):
                continue
            update = provider_purge.strip_biometrics_row(row, PROVIDER)
            if update == {}:
                continue
            if update is None:
                db.table("biometrics").delete().eq("id", row["id"]).execute()
            else:
                update[API_MARKER] = False
                db.table("biometrics").update(update).eq("id", row["id"]).execute()
            removed += 1
        if len(rows) < _BIO_PAGE:
            return removed
        last_id = str(rows[-1]["id"])


def purge_garmin_data(
    db: Any,
    athlete_id: str,
    *,
    activities: bool = True,
    health: bool = True,
    since: Any = None,
    workout_ids: Any = None,
    dates: Any = None,
) -> dict[str, int]:
    """Delete data that came from Garmin's API (Garmin's terms require it once the user
    withdraws consent; it is what the app tells the user will happen). ``since`` is when
    the official connection started (``consented_at``): Garmin rows from before it that
    the API never touched came from the user's own earlier password login and are kept.
    None = unknown: every Garmin row goes.

    ``workout_ids`` / ``dates`` (ISO days) narrow the activity / health purge to those
    workouts / days (the ingest undoing a write that raced a purge); None = all."""
    start = _since(since)
    ids = None if workout_ids is None else sorted({str(w) for w in workout_ids})
    days = None if dates is None else sorted({str(d)[:10] for d in dates})
    out: dict[str, int] = {}
    if activities and ids != []:
        out["workouts"] = _purge_activities(db, athlete_id, start, ids)
    if health and days != []:
        out["health_rows"] = _purge_health(db, athlete_id, start, days)
    return out


def has_garmin_history(db: Any, athlete_id: str) -> bool:
    """Whether any Garmin-sourced rows are left (the credential-era history a purge keeps)."""
    for table in ("workouts", "sleep_periods", "heart_rate_series", "weigh_ins"):
        res = db.table(table).select("id").eq("athlete_id", athlete_id).eq("source", PROVIDER).limit(1).execute()
        if getattr(res, "data", None):
            return True
    return False


async def _after_purge(db: Any, athlete_id: str) -> None:
    """Recompute what the purged rows fed (PMC, daily strain) and drop caches. Best effort."""
    from app.core.cache_invalidation import invalidate_athlete_caches
    from app.services.processing import recalculate_tss_history, refresh_all_daily_strain_sync

    try:
        await asyncio.to_thread(recalculate_tss_history, athlete_id, db)
        await asyncio.to_thread(refresh_all_daily_strain_sync, db, athlete_id)
    except Exception:  # noqa: BLE001
        logger.warning("[garmin_official] recompute after purge failed athlete_id=%s", athlete_id, exc_info=True)
    try:
        await invalidate_athlete_caches(athlete_id, workouts=True, profile=True)
    except Exception:  # noqa: BLE001
        logger.warning("[garmin_official] cache invalidation after purge failed", exc_info=True)


# ---------------------------------------------------------------------------
# Follow-up purge (in-flight writes)
# ---------------------------------------------------------------------------
#
# The ingest checks the connection right before each write and again right after it
# (garmin_official_ingest._confirm_write: a write that raced a purge undoes itself). What
# that can miss (the replica died between the write and its second check, the check's read
# failed, or a replica still on the previous release, which has no second check) is caught
# by a second purge pass a few minutes later, longer than any single write takes.

PURGE_FOLLOWUP_DELAY_S = 300


def enqueue_purge_followup(
    db: Any, athlete_id: str, connection_id: Any, since: Any, *,
    activities: bool, health: bool, reason: str,
) -> bool:
    """Queue the delayed second pass of a purge (garmin_webhook_jobs, kind purge_followup).
    The payload carries what the pass needs once the oauth row is gone. Never raises: a
    failure is logged (the ingest's own post-write check still covers the race)."""
    from app.services import garmin_official_jobs as jobs

    payload = {
        "athlete_id": athlete_id,
        "connection_id": None if connection_id in (None, ANY_CONNECTION) else str(connection_id),
        "since": None if since is None else str(since),
        "activities": bool(activities),
        "health": bool(health),
        "reason": reason,
    }
    try:
        job = jobs.enqueue_webhook_job(db, jobs.KIND_PURGE_FOLLOWUP, payload, delay_s=PURGE_FOLLOWUP_DELAY_S)
    except Exception:  # noqa: BLE001
        job = None
    if not isinstance(job, dict):
        logger.error("[garmin_official] couldn't queue the follow-up purge athlete_id=%s reason=%s", athlete_id, reason)
        return False
    return True


async def run_purge_followup(db: Any, payload: dict[str, Any]) -> dict[str, Any]:
    """The delayed second pass of a purge: the same purge (kinds, ``since``) again, for
    rows written after the first pass by a write already in flight. Idempotent. Raises on
    a database error (the job is retried).

    * No Garmin row any more (disconnected): purge the kinds again.
    * The same connection generation, being torn down (tokens blanked): purge again.
    * The same generation, still connected (a permission narrowing): purge only the kinds
      still not granted; a kind shared again since is left alone.
    * Any other row (the athlete reconnected, or linked another way): skipped. Rows the old
      connection wrote late can't be told apart from the new connection's (same days, same
      upsert keys, the marker set by both), so nothing is deleted on a guess."""
    athlete_id = str(payload.get("athlete_id") or "")
    if not athlete_id:
        return {"skipped": "no_athlete"}
    connection_id = payload.get("connection_id")
    activities = bool(payload.get("activities"))
    health = bool(payload.get("health"))
    row = await asyncio.to_thread(load_connection, db, athlete_id)
    if row is not None:
        if row.get("auth_method") != AUTH_METHOD_OAUTH2 or row.get("connection_id") != connection_id:
            logger.info("[garmin_official] follow-up purge skipped: athlete reconnected athlete_id=%s", athlete_id)
            return {"skipped": "reconnected"}
        if not _is_blanked(row):
            granted = row.get("granted_permissions")
            if granted is None:  # unknown = allowed: never purge on a guess
                activities = health = False
            else:
                activities = activities and PERMISSION_ACTIVITY not in granted
                health = health and PERMISSION_HEALTH not in granted
            if not (activities or health):
                logger.info("[garmin_official] follow-up purge skipped: shared again athlete_id=%s", athlete_id)
                return {"skipped": "granted_again"}
    purged = await asyncio.to_thread(
        purge_garmin_data, db, athlete_id, activities=activities, health=health, since=payload.get("since"),
    )
    if any(purged.values()):
        logger.warning(
            "[garmin_official] follow-up purge removed late rows athlete_id=%s reason=%s purged=%s",
            athlete_id, payload.get("reason"), purged,
        )
        await _after_purge(db, athlete_id)
    return {"purged": purged}


def _skipped(reason: str) -> dict[str, Any]:
    return {"deregistered": None, "purged": {}, "kept_history": False, "skipped": reason}


async def disconnect(
    db: Any,
    athlete_id: str,
    *,
    call_garmin: bool = True,
    purge: bool = True,
    reason: str = "user",
    connection_id: Any = ANY_CONNECTION,
) -> dict[str, Any]:
    """End a Garmin connection, in an order that is safe to retry:

    1. With ``call_garmin``: DELETE the registration at Garmin. If Garmin doesn't confirm
       it, raise GarminDeregistrationFailed and change nothing, so the user (or Garmin's
       redelivery) can retry with the token still stored.
    2. Blank the stored tokens (official rows): a retry after a later failure doesn't
       call Garmin with a token it already invalidated, the refresh sweep skips the row
       and the ingest stops writing (``still_connected`` is False).
    3. Purge data that came through the API (``purge``, official rows only; see
       ``purge_garmin_data``). An error raises with the row still present, so a retry
       finds it again.
    4. Delete the oauth_tokens row.

    Every step acts on one connection generation only: ``connection_id`` when given
    (what the caller read; e.g. a deregistration notification), else the row read here.
    A missing row or a different generation (overlapping disconnect already finished,
    user reconnected) skips everything: nothing is purged on a guess. The result then
    carries ``skipped``."""
    row = await asyncio.to_thread(load_connection, db, athlete_id)
    if not row:
        return _skipped("not_connected")
    generation = row.get("connection_id")
    if connection_id is not ANY_CONNECTION and generation != connection_id:
        logger.info("[garmin_official] disconnect skipped: connection changed athlete_id=%s reason=%s", athlete_id, reason)
        return _skipped("connection_changed")
    official = row.get("auth_method") == AUTH_METHOD_OAUTH2
    deregistered: bool | None = None
    if call_garmin and official and (row.get("access_token") or row.get("refresh_token")):
        deregistered = await deregister(db, athlete_id, row)
        if not deregistered:
            raise GarminDeregistrationFailed("Garmin did not confirm the deregistration")
    if official and (purge or deregistered):
        q = (
            db.table("oauth_tokens")
            .update({"access_token": "", "refresh_token": None})
            .eq("athlete_id", athlete_id)
            .eq("provider", PROVIDER)
        )
        blanked = await asyncio.to_thread(match_connection(q, generation).execute)
        if not getattr(blanked, "data", None):
            logger.info("[garmin_official] disconnect stopped: connection changed athlete_id=%s reason=%s", athlete_id, reason)
            return {**_skipped("connection_changed"), "deregistered": deregistered}
    purged: dict[str, int] = {}
    kept_history = False
    if purge and official:
        # Queued before the purge: it also catches a write that lands during it.
        await asyncio.to_thread(
            enqueue_purge_followup, db, athlete_id, generation, row.get("consented_at"),
            activities=True, health=True, reason=reason,
        )
        purged = await asyncio.to_thread(purge_garmin_data, db, athlete_id, since=row.get("consented_at"))
        await _after_purge(db, athlete_id)
        try:
            kept_history = await asyncio.to_thread(has_garmin_history, db, athlete_id)
        except Exception:  # noqa: BLE001 - informational only
            logger.warning("[garmin_official] history check failed athlete_id=%s", athlete_id, exc_info=True)
    q = db.table("oauth_tokens").delete().eq("athlete_id", athlete_id).eq("provider", PROVIDER)
    await asyncio.to_thread(match_connection(q, generation).execute)
    logger.info(
        "[garmin_official] disconnected athlete_id=%s reason=%s deregistered=%s purged=%s",
        athlete_id, reason, deregistered, purged,
    )
    return {"deregistered": deregistered, "purged": purged, "kept_history": kept_history}


# ---------------------------------------------------------------------------
# Lifecycle notifications from Garmin
# ---------------------------------------------------------------------------


def notification_entries(payload: Any, key: str) -> list[dict[str, Any]]:
    items = payload.get(key) if isinstance(payload, dict) else None
    return [e for e in (items or []) if isinstance(e, dict)] if isinstance(items, list) else []


def _linked_after(row: dict[str, Any], received_at: Any) -> bool:
    """True when the connection was (re)linked after the notification arrived: a queued
    notification retried later must not act on the newer connection (Garmin user ids stay
    the same across re-registrations)."""
    received = received_at if isinstance(received_at, datetime) else _parse_ts(received_at)
    consented = _parse_ts(row.get("consented_at"))
    return bool(received and consented and consented > received)


async def handle_deregistrations(
    db: Any, entries: Iterable[dict[str, Any]], *, received_at: Any = None
) -> int:
    """The user removed Astraphe AI in Garmin Connect: delete tokens and purge Garmin data.
    Garmin already dropped the registration, so it isn't called back. ``received_at``
    (queued retries): skip a connection linked after the notification. Returns count."""
    handled = 0
    for entry in entries:
        garmin_user_id = entry.get("userId")
        if not garmin_user_id:
            continue
        row = await asyncio.to_thread(load_connection_by_garmin_user, db, str(garmin_user_id))
        if not row:
            continue
        if _linked_after(row, received_at):
            logger.info("[garmin_official] deregistration predates the current connection; skipped")
            continue
        out = await disconnect(
            db, row["athlete_id"], call_garmin=False, reason="garmin_deregistration",
            connection_id=row.get("connection_id"),
        )
        if not out.get("skipped"):
            handled += 1
    return handled


async def handle_permission_changes(
    db: Any, entries: Iterable[dict[str, Any]], *, received_at: Any = None
) -> int:
    """The user changed what they share in Garmin Connect. Store the new permissions (asking
    Garmin when we can, else trusting the notification) and purge data of any kind no
    longer shared. The registration and tokens are kept even when nothing is shared: per
    Garmin's docs the token stays valid and sharing can be turned back on. An
    ``invalid_grant`` while refreshing leaves the permissions unknown (the notification's
    list is used, if any); revocation is left to the refresh sweep, whose circuit breaker
    and 24 h confirmation protect against a mass purge. Returns count.
    Raises GarminOfficialError (after handling the rest) when an entry's permissions
    couldn't be determined, so the webhook answers 500 and Garmin redelivers."""
    handled = 0
    unresolved: list[str] = []
    for entry in entries:
        garmin_user_id = entry.get("userId")
        if not garmin_user_id:
            continue
        row = await asyncio.to_thread(load_connection_by_garmin_user, db, str(garmin_user_id))
        if not row:
            continue
        if _linked_after(row, received_at):
            logger.info("[garmin_official] permission change predates the current connection; skipped")
            continue
        athlete_id = row["athlete_id"]
        generation = row.get("connection_id")
        permissions: list[str] | None = None
        try:
            token = await get_valid_access_token(db, athlete_id, row)
            if token:
                permissions = await fetch_permissions(token)
        except GarminTokenRevoked:
            # One invalid_grant is not proof the grant is gone (a Garmin fault or a
            # config problem answers the same way), and acting on it here would bypass the
            # refresh sweep's circuit breaker. Treat the permissions as unknown: use the
            # notification's list if it has one, else retry; the sweep handles revocation.
            logger.warning(
                "[garmin_official] refresh rejected (invalid_grant) during a permission change; "
                "using the notification athlete_id=%s", athlete_id,
            )
        except Exception:  # noqa: BLE001
            logger.warning("[garmin_official] permissions re-fetch failed; using notification", exc_info=True)
        if permissions is None:
            raw = entry.get("permissions")
            if not isinstance(raw, list):
                # Unknown is not "nothing granted": never purge on a guess. Fail so
                # Garmin redelivers once its API answers again.
                unresolved.append(str(garmin_user_id))
                continue
            permissions = _normalize_permissions(raw)
            if permissions is None:
                unresolved.append(str(garmin_user_id))
                continue
        granted = set(permissions)
        q = (
            db.table("oauth_tokens")
            .update({"granted_permissions": sorted(granted)})
            .eq("athlete_id", athlete_id)
            .eq("provider", PROVIDER)
            .eq("auth_method", AUTH_METHOD_OAUTH2)
        )
        stored = await asyncio.to_thread(match_connection(q, generation).execute)
        if not getattr(stored, "data", None):
            # Disconnected or reconnected meanwhile: this change was about a connection
            # that no longer exists, so nothing is purged on its behalf.
            logger.info("[garmin_official] permission change for a replaced connection; skipped")
            continue
        lost_activity = PERMISSION_ACTIVITY not in granted
        lost_health = PERMISSION_HEALTH not in granted
        if lost_activity or lost_health:  # idempotent: re-purging an empty kind is a no-op
            await asyncio.to_thread(
                enqueue_purge_followup, db, athlete_id, generation, row.get("consented_at"),
                activities=lost_activity, health=lost_health, reason="permission_change",
            )
            purged = await asyncio.to_thread(
                purge_garmin_data, db, athlete_id,
                activities=lost_activity, health=lost_health, since=row.get("consented_at"),
            )
            await _after_purge(db, athlete_id)
            logger.info("[garmin_official] permissions narrowed athlete_id=%s purged=%s", athlete_id, purged)
        handled += 1
    if unresolved:
        raise GarminOfficialError(f"permissions unknown for {len(unresolved)} user(s); retry later")
    return handled


async def handle_lifecycle_payload(db: Any, payload: Any) -> dict[str, int]:
    """Dispatch the lifecycle parts of a Garmin notification body. Safe to call from a
    combined webhook too: other keys are ignored."""
    return {
        "deregistrations": await handle_deregistrations(db, notification_entries(payload, "deregistrations")),
        "userPermissionsChange": await handle_permission_changes(db, notification_entries(payload, "userPermissionsChange")),
    }


def needs_reconnect(row: dict[str, Any] | None) -> bool:
    """A credential (password login) row on a server where that login is switched off:
    the session is never polled again, so the user must reconnect through Garmin."""
    if not row:
        return False
    method = row.get("auth_method") or AUTH_METHOD_CREDENTIAL
    return method == AUTH_METHOD_CREDENTIAL and not settings.GARMIN_CREDENTIAL_LOGIN_ENABLED


def last_sync_at(row: dict[str, Any] | None) -> str | None:
    """When data last arrived: the last processed push (official) or the poll cursor day
    (credential)."""
    if not row:
        return None
    if row.get("auth_method") == AUTH_METHOD_OAUTH2:
        return row.get("last_push_at")
    return row.get("last_synced_on")


def connection_summary(row: dict[str, Any] | None) -> dict[str, Any]:
    """Non-secret connection details for the app."""
    if not row:
        return {
            "connected": False, "auth_method": None, "permissions": [], "device_model": None,
            "needs_reconnect": False, "last_push_at": None,
        }
    return {
        "connected": True,
        "auth_method": row.get("auth_method") or AUTH_METHOD_CREDENTIAL,
        "permissions": list(row.get("granted_permissions") or []),
        "device_model": clean_device_name(row.get("device_model")),
        "needs_reconnect": needs_reconnect(row),
        "last_push_at": row.get("last_push_at"),
    }


def pending_link_data(
    token_data: dict[str, Any], garmin_user_id: str, permissions: list[str] | None, consented_at: str
) -> dict[str, Any]:
    return {
        **token_fields(token_data),
        "garmin_user_id": garmin_user_id,
        "permissions": permissions,
        "consented_at": consented_at,
        "consent_version": CONSENT_VERSION,
    }

