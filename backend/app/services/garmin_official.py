"""Official Garmin Connect Developer Program: OAuth 2.0 PKCE connect and user lifecycle.

Spec: Garmin's "OAuth2.0 PKCE Specification" (developerportal.garmin.com, OAuth2PKCE.pdf).
Garmin moved the Connect Developer Program from OAuth 1.0a to OAuth 2.0 with PKCE (S256):

- Authorize (browser GET): ``https://connect.garmin.com/oauth2Confirm`` with
  ``response_type=code, client_id, code_challenge, code_challenge_method=S256,
  redirect_uri, state``. Garmin redirects to ``redirect_uri?code=..&state=..``.
- Token (POST form): ``https://connectapi.garmin.com/di-oauth2-service/oauth/token`` with
  ``grant_type=authorization_code, client_id, client_secret, code, code_verifier,
  redirect_uri``; refresh with ``grant_type=refresh_token``. The response has
  ``access_token, expires_in`` (86400 s), ``refresh_token, refresh_token_expires_in``
  (about 90 days). A new refresh token comes back on every refresh, so the stored one
  must always be replaced. Garmin recommends refreshing 600 s or more before expiry.
- ``GET https://apis.garmin.com/wellness-api/rest/user/id`` -> ``{"userId": ".."}``: stable
  across re-registrations; pushes and pings carry it.
- ``GET .../wellness-api/rest/user/permissions`` -> the permissions the user granted
  (``ACTIVITY_EXPORT``, ``HEALTH_EXPORT``, ...). Later changes arrive as a user-permission
  notification.
- ``DELETE .../wellness-api/rest/user/registration``: must be called when the user
  disconnects or deletes their account in our app.

Only auth and lifecycle live here. Data pushes (activities, dailies, sleeps, HRV, body
composition) are handled by the ``/garmin/webhook`` ingest (``garmin_official_ingest``).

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
CONSENT_VERSION = "2026-12-31"

PERMISSION_ACTIVITY = "ACTIVITY_EXPORT"
PERMISSION_HEALTH = "HEALTH_EXPORT"
EXPORT_PERMISSIONS = frozenset({PERMISSION_ACTIVITY, PERMISSION_HEALTH})

PKCE_TTL_SEC = 600  # matches the signed OAuth state's lifetime
_REFRESH_SKEW_SEC = 15 * 60  # Garmin: subtract >= 600 s from expires_in
_REFRESH_LOCK_SEC = 5 * 60
_DEFAULT_ACCESS_TTL_SEC = 86400  # Garmin's documented expires_in
_HTTP_TIMEOUT = 15.0

_pending_verifiers: dict[str, tuple[float, str]] = {}


class GarminOfficialError(Exception):
    """A Garmin API call failed (network error, 5xx or unexpected response)."""


class GarminTokenRevoked(GarminOfficialError):
    """Garmin rejected the token or refresh token (user deregistered or revoked access)."""


class GarminDeregistrationFailed(GarminOfficialError):
    """Garmin didn't confirm the DELETE registration; the connection is kept for a retry."""


class GarminPkceUnavailable(Exception):
    """The PKCE verifier can't be stored or found (no Redis in production, expired, reused)."""


def is_configured() -> bool:
    return bool((settings.GARMIN_CONSUMER_KEY or "").strip() and (settings.GARMIN_CONSUMER_SECRET or "").strip())


def redirect_uri() -> str:
    base = settings.APP_BASE_URL.strip().rstrip("/")
    return f"{base}{settings.API_PREFIX}/sync/oauth/garmin/callback"


def _api(path: str) -> str:
    return f"{settings.GARMIN_API_BASE.rstrip('/')}/wellness-api/rest/{path.lstrip('/')}"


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
    if resp.status_code in (400, 401, 403):
        # invalid_grant / revoked refresh token / bad code. Never log the body: it can
        # echo the code or token.
        raise GarminTokenRevoked(f"token endpoint returned HTTP {resp.status_code}")
    if resp.status_code >= 300:
        raise GarminOfficialError(f"token endpoint returned HTTP {resp.status_code}")
    try:
        body = resp.json()
    except ValueError as exc:
        raise GarminOfficialError("token endpoint returned non-JSON") from exc
    if not isinstance(body, dict) or not body.get("access_token"):
        raise GarminOfficialError("token endpoint returned no access_token")
    return body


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
            resp = await client.get(_api(path), headers={"Authorization": f"Bearer {access_token}"})
    except httpx.HTTPError as exc:
        raise GarminOfficialError(f"GET {path} failed: {type(exc).__name__}") from exc
    if resp.status_code in (401, 403):
        raise GarminTokenRevoked(f"GET {path} returned HTTP {resp.status_code}")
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


def _normalize_permissions(raw: Any) -> list[str]:
    if isinstance(raw, dict):
        raw = raw.get("permissions", raw.get("userPermissions"))
    if not isinstance(raw, (list, tuple, set)):
        return []
    return sorted({str(p).strip().upper() for p in raw if isinstance(p, str) and p.strip()})


async def fetch_permissions(access_token: str) -> list[str]:
    return _normalize_permissions(await _api_get(access_token, "user/permissions"))


async def delete_registration(access_token: str) -> bool:
    """DELETE the user's registration at Garmin. True on 2xx, or 404 (no registration).
    Raises GarminTokenRevoked on 401/403: the token was refused, which can also mean it is
    merely stale, so callers refresh and retry (see ``deregister``) instead of assuming
    the registration is gone. False on other errors."""
    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
            resp = await client.delete(
                _api("user/registration"), headers={"Authorization": f"Bearer {access_token}"}
            )
    except httpx.HTTPError as exc:
        logger.warning("garmin deregistration request failed: %s", type(exc).__name__)
        return False
    if resp.status_code < 300 or resp.status_code == 404:
        return True
    if resp.status_code in (401, 403):
        raise GarminTokenRevoked(f"DELETE user/registration returned HTTP {resp.status_code}")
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
    "expires_at,refresh_expires_at,granted_permissions,device_model"
)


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
    """The official (oauth2) row for a Garmin API user id, or None."""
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


async def _claim_and_refresh(db: Any, athlete_id: str, refresh_token: str) -> dict[str, Any] | None:
    """Refresh under the same atomic DB claim WHOOP uses (oauth_tokens.refresh_lock_expires_at),
    so two replicas never spend one rotating refresh token. The row is re-read after the
    claim: if another replica rotated the token since the caller read it, that newer
    token is returned instead of spending the stale one (Garmin would reject it, which
    looks exactly like a revoked grant). Returns the plaintext token fields, or None if
    another replica holds the claim."""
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

    async def _release() -> None:
        await asyncio.to_thread(
            db.table("oauth_tokens").update(release).eq("athlete_id", athlete_id).eq("provider", PROVIDER).execute
        )

    try:
        current = await asyncio.to_thread(load_connection, db, athlete_id)
    except Exception:
        await _release()
        raise
    if not current or not current.get("refresh_token"):
        await _release()
        return None
    if current["refresh_token"] != refresh_token:
        await _release()
        return {k: current.get(k) for k in ("access_token", "refresh_token", "expires_at", "refresh_expires_at")}
    try:
        token_data = await refresh_tokens(refresh_token)
    except Exception:
        await _release()
        raise
    fields = token_fields(token_data, refresh_token, current.get("refresh_expires_at"))
    await asyncio.to_thread(
        db.table("oauth_tokens")
        .update({**encrypt_oauth_fields(dict(fields)), **release})
        .eq("athlete_id", athlete_id)
        .eq("provider", PROVIDER)
        .execute
    )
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
    Garmin rejects our refresh token (the grant is already gone). A refused access
    token is refreshed and the DELETE retried once."""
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
    except GarminTokenRevoked:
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
    except GarminTokenRevoked:
        logger.warning("[garmin_official] deregistration refused with a freshly refreshed token")
        return False


async def refresh_expiring_tokens(db: Any) -> int:
    """Proactive sweep (token_refresh loop): refresh official Garmin tokens that expire
    within the hour. Garmin only pushes to us, so nothing else would ever use the refresh
    token, and after ~90 days it would expire, leaving no way to call DELETE registration
    when the user disconnects. Returns how many were refreshed."""
    cutoff = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    try:
        res = await asyncio.to_thread(
            db.table("oauth_tokens")
            .select("athlete_id,refresh_token,expires_at")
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
    for raw in getattr(res, "data", None) or []:
        row = decrypt_oauth_row(raw) or {}
        athlete_id, refresh_token = row.get("athlete_id"), row.get("refresh_token")
        if not athlete_id or not refresh_token:
            continue
        try:
            if await _claim_and_refresh(db, athlete_id, refresh_token):
                done += 1
        except GarminTokenRevoked:
            # The grant is gone (deregistered at Garmin without us hearing about it),
            # unless another replica rotated the token after we read it.
            current = await asyncio.to_thread(load_connection, db, athlete_id)
            if not current or current.get("refresh_token") != refresh_token:
                continue
            logger.warning("[garmin_official] refresh token rejected; disconnecting athlete_id=%s", athlete_id)
            try:
                await disconnect(db, athlete_id, call_garmin=False, reason="refresh_revoked")
            except Exception:  # noqa: BLE001
                logger.warning("[garmin_official] disconnect after revoked refresh failed", exc_info=True)
        except Exception:  # noqa: BLE001
            logger.warning("[garmin_official] refresh failed athlete_id=%s", athlete_id, exc_info=True)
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


def record_device_model(db: Any, garmin_user_id: str, device_name: str | None) -> None:
    """For the push ingest: remember the reporting device ("Forerunner 965") so the app
    can show "Garmin Forerunner 965" next to Garmin data (Garmin brand guidelines)."""
    name = clean_device_name(device_name)
    if not garmin_user_id or not name:
        return
    db.table("oauth_tokens").update({"device_model": name}).eq("provider", PROVIDER).eq(
        "external_user_id", str(garmin_user_id)
    ).eq("auth_method", AUTH_METHOD_OAUTH2).execute()


# ---------------------------------------------------------------------------
# Purge Garmin-sourced data
# ---------------------------------------------------------------------------

_HEALTH_SOURCE_TABLES = ("sleep_periods", "sleep_stage_segments", "heart_rate_series", "weigh_ins")


def _purge_activities(db: Any, athlete_id: str) -> int:
    from app.services.stream_storage import BUCKET_ID, storage_object_path

    res = db.table("workouts").select("id").eq("athlete_id", athlete_id).eq("source", PROVIDER).execute()
    ids = [r["id"] for r in (getattr(res, "data", None) or []) if r.get("id")]
    if not ids:
        return 0
    try:
        bucket = db.storage.from_(BUCKET_ID)
        paths = [storage_object_path(athlete_id, wid) for wid in ids]
        for i in range(0, len(paths), 100):
            bucket.remove(paths[i : i + 100])
    except Exception:  # noqa: BLE001 - rows go regardless; orphaned blobs are unreadable without them
        logger.warning("[garmin_official] stream blob cleanup failed athlete_id=%s", athlete_id, exc_info=True)
    for i in range(0, len(ids), 200):
        db.table("workouts").delete().eq("athlete_id", athlete_id).in_("id", ids[i : i + 200]).execute()
    return len(ids)


def _purge_health(db: Any, athlete_id: str) -> int:
    removed = 0
    # Errors propagate: disconnect() keeps the token row until the purge succeeds, so a
    # retry (the user, or Garmin redelivering the notification) finishes the job.
    for table in _HEALTH_SOURCE_TABLES:
        res = db.table(table).delete().eq("athlete_id", athlete_id).eq("source", PROVIDER).execute()
        removed += len(getattr(res, "data", None) or [])
    # Daily biometrics are merged across sources; metric_sources says which field came from
    # where. Clear the Garmin fields; drop the row when Garmin supplied everything in it.
    res = (
        db.table("biometrics")
        .select("id,metric_sources,hrv_source")
        .eq("athlete_id", athlete_id)
        .execute()
    )
    for row in getattr(res, "data", None) or []:
        sources = dict(row.get("metric_sources") or {})
        garmin_fields = [f for f, src in sources.items() if src == PROVIDER]
        hrv_from_garmin = row.get("hrv_source") == PROVIDER
        if not garmin_fields and not hrv_from_garmin:
            continue
        if garmin_fields and len(garmin_fields) == len(sources):
            db.table("biometrics").delete().eq("id", row["id"]).execute()
            removed += 1
            continue
        update: dict[str, Any] = {f: None for f in garmin_fields}
        for f in garmin_fields:
            sources.pop(f, None)
        update["metric_sources"] = sources
        if hrv_from_garmin:
            update["hrv_source"] = None
            update.setdefault("hrv_rmssd", None)
        db.table("biometrics").update(update).eq("id", row["id"]).execute()
        removed += 1
    return removed


def purge_garmin_data(db: Any, athlete_id: str, *, activities: bool = True, health: bool = True) -> dict[str, int]:
    """Delete data that came from Garmin. Garmin's API terms require it once the user
    withdraws consent, and it is what the app tells the user will happen."""
    out: dict[str, int] = {}
    if activities:
        out["workouts"] = _purge_activities(db, athlete_id)
    if health:
        out["health_rows"] = _purge_health(db, athlete_id)
    return out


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


async def disconnect(
    db: Any,
    athlete_id: str,
    *,
    call_garmin: bool = True,
    purge: bool = True,
    reason: str = "user",
) -> dict[str, Any]:
    """End an official Garmin connection, in an order that is safe to retry:

    1. With ``call_garmin``: DELETE the registration at Garmin. If Garmin doesn't confirm
       it, raise GarminDeregistrationFailed and change nothing, so the user (or Garmin's
       redelivery) can retry with the token still stored. Once confirmed, the stored
       tokens are blanked at once, so a retry after a later failure doesn't call Garmin
       with a token it already invalidated.
    2. Purge Garmin-sourced data (``purge``). An error raises with the row still present,
       so a retry finds it again.
    3. Delete the oauth_tokens row.
    """
    row = await asyncio.to_thread(load_connection, db, athlete_id)
    deregistered: bool | None = None
    if (
        call_garmin
        and row
        and row.get("auth_method") == AUTH_METHOD_OAUTH2
        and (row.get("access_token") or row.get("refresh_token"))
    ):
        deregistered = await deregister(db, athlete_id, row)
        if not deregistered:
            raise GarminDeregistrationFailed("Garmin did not confirm the deregistration")
        await asyncio.to_thread(
            db.table("oauth_tokens")
            .update({"access_token": "", "refresh_token": None})
            .eq("athlete_id", athlete_id)
            .eq("provider", PROVIDER)
            .execute
        )
    purged: dict[str, int] = {}
    if purge:
        purged = await asyncio.to_thread(purge_garmin_data, db, athlete_id)
        await _after_purge(db, athlete_id)
    await asyncio.to_thread(
        db.table("oauth_tokens").delete().eq("athlete_id", athlete_id).eq("provider", PROVIDER).execute
    )
    logger.info(
        "[garmin_official] disconnected athlete_id=%s reason=%s deregistered=%s purged=%s",
        athlete_id, reason, deregistered, purged,
    )
    return {"deregistered": deregistered, "purged": purged}


# ---------------------------------------------------------------------------
# Lifecycle notifications from Garmin
# ---------------------------------------------------------------------------


def notification_entries(payload: Any, key: str) -> list[dict[str, Any]]:
    items = payload.get(key) if isinstance(payload, dict) else None
    return [e for e in (items or []) if isinstance(e, dict)] if isinstance(items, list) else []


async def handle_deregistrations(db: Any, entries: Iterable[dict[str, Any]]) -> int:
    """The user removed Astraphe AI in Garmin Connect: delete tokens and purge Garmin data.
    Garmin already dropped the registration, so it isn't called back. Returns count."""
    handled = 0
    for entry in entries:
        garmin_user_id = entry.get("userId")
        if not garmin_user_id:
            continue
        row = await asyncio.to_thread(load_connection_by_garmin_user, db, str(garmin_user_id))
        if not row:
            continue
        await disconnect(db, row["athlete_id"], call_garmin=False, reason="garmin_deregistration")
        handled += 1
    return handled


async def handle_permission_changes(db: Any, entries: Iterable[dict[str, Any]]) -> int:
    """The user changed what they share in Garmin Connect. Store the new permissions (asking
    Garmin when we can, else trusting the notification), purge data of any kind no longer
    shared, and disconnect entirely when nothing exportable is left. Returns count.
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
        athlete_id = row["athlete_id"]
        permissions: list[str] | None = None
        try:
            token = await get_valid_access_token(db, athlete_id, row)
            if token:
                permissions = await fetch_permissions(token)
        except GarminTokenRevoked:
            await disconnect(db, athlete_id, call_garmin=False, reason="permission_change_revoked")
            handled += 1
            continue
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
        granted = set(permissions)
        if not granted & EXPORT_PERMISSIONS:
            await disconnect(db, athlete_id, call_garmin=True, reason="permissions_withdrawn")
            handled += 1
            continue
        await asyncio.to_thread(
            db.table("oauth_tokens")
            .update({"granted_permissions": sorted(granted)})
            .eq("athlete_id", athlete_id)
            .eq("provider", PROVIDER)
            .execute
        )
        lost_activity = PERMISSION_ACTIVITY not in granted
        lost_health = PERMISSION_HEALTH not in granted
        if lost_activity or lost_health:  # idempotent: re-purging an empty kind is a no-op
            purged = await asyncio.to_thread(
                purge_garmin_data, db, athlete_id, activities=lost_activity, health=lost_health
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


def connection_summary(row: dict[str, Any] | None) -> dict[str, Any]:
    """Non-secret connection details for the app."""
    if not row:
        return {"connected": False, "auth_method": None, "permissions": [], "device_model": None}
    return {
        "connected": True,
        "auth_method": row.get("auth_method") or AUTH_METHOD_CREDENTIAL,
        "permissions": list(row.get("granted_permissions") or []),
        "device_model": clean_device_name(row.get("device_model")),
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

