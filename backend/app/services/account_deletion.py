"""Revoke third-party grants before an account is deleted."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx

from app.services.token_crypto import decrypt_oauth_row, encrypt_token

logger = logging.getLogger(__name__)

STRAVA_DEAUTHORIZE_URL = "https://www.strava.com/oauth/deauthorize"


def _whoop_revoke_url() -> str:
    from app.services.whoop import _v2_base

    return f"{_v2_base()}/user/access"


async def revoke_provider_grants(admin_db: Any, athlete_id: str) -> dict[str, bool]:
    """
    Best effort: tell WHOOP, Strava and Garmin (official connection) to drop Astraphe AI's
    access, so deleting the account also stops the providers sending us this person's
    data. An unofficial Garmin session and Intervals (API key) have nothing to revoke;
    their rows go with the account. Returns provider -> revoked.
    """
    out: dict[str, bool] = {}
    garmin = await _deregister_garmin(admin_db, athlete_id)
    if garmin is not None:
        out["garmin"] = garmin
    try:
        res = (
            await asyncio.to_thread(
                admin_db.table("oauth_tokens")
                .select("provider,access_token")
                .eq("athlete_id", athlete_id)
                .in_("provider", ["strava", "whoop"])
                .execute
            )
        )
        rows = res.data or []
    except Exception as e:  # noqa: BLE001
        logger.warning("account deletion: couldn't read tokens for athlete_id=%s: %s", athlete_id, e, exc_info=True)
        return out

    async with httpx.AsyncClient(timeout=10.0) as client:
        for raw in rows:
            row = decrypt_oauth_row(raw) or {}
            provider, token = row.get("provider"), row.get("access_token")
            if not provider or not token:
                continue
            try:
                if provider == "strava":
                    resp = await client.post(STRAVA_DEAUTHORIZE_URL, data={"access_token": token})
                else:
                    resp = await client.delete(_whoop_revoke_url(), headers={"Authorization": f"Bearer {token}"})
                out[provider] = resp.status_code < 300
                if resp.status_code >= 300:
                    logger.warning(
                        "account deletion: %s revoke returned HTTP %s for athlete_id=%s",
                        provider, resp.status_code, athlete_id,
                    )
            except Exception as e:  # noqa: BLE001
                logger.warning("account deletion: %s revoke failed for athlete_id=%s: %s", provider, athlete_id, e, exc_info=True)
                out[provider] = False
    return out


async def _deregister_garmin(admin_db: Any, athlete_id: str) -> bool | None:
    """DELETE the Garmin registration (Garmin requires it when the user deletes their
    account in our app). None when there is no official Garmin connection. The
    Garmin-sourced rows go with the account (ON DELETE CASCADE)."""
    from app.services import garmin_official

    try:
        row = await asyncio.to_thread(garmin_official.load_connection, admin_db, athlete_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("account deletion: couldn't read Garmin connection for athlete_id=%s: %s", athlete_id, type(e).__name__)
        return None
    if not row or row.get("auth_method") != garmin_official.AUTH_METHOD_OAUTH2:
        return None
    try:
        return await garmin_official.deregister(admin_db, athlete_id, row)
    except Exception as e:  # noqa: BLE001
        logger.warning("account deletion: garmin deregistration failed for athlete_id=%s: %s", athlete_id, type(e).__name__)
        return False


# --- storage and caches (not covered by ON DELETE CASCADE) -----------------------------------

STREAMS_BUCKET = "activity-streams"  # {athlete_id}/{workout_id}.json.gz (stream_storage.py)
UPLOADS_BUCKET = "coach-uploads"  # coach/{user_id}/{conversation_id}/{file} (app api.ts)
EXPORTS_BUCKET = "account-exports"  # {user_id}/{job_id}.zip (account_export_jobs.py)
_LIST_PAGE = 1000
_REMOVE_CHUNK = 100
_MAX_DEPTH = 4


def _list_object_paths(bucket: Any, prefix: str, depth: int = 0) -> list[str]:
    """Every object path under prefix (folders are walked; Storage lists one level at a time)."""
    out: list[str] = []
    offset = 0
    while True:
        items = bucket.list(prefix, {"limit": _LIST_PAGE, "offset": offset}) or []
        for item in items:
            name = item.get("name")
            if not name:
                continue
            path = f"{prefix}/{name}"
            if item.get("id") is None:  # a folder
                if depth < _MAX_DEPTH:
                    out.extend(_list_object_paths(bucket, path, depth + 1))
            else:
                out.append(path)
        if len(items) < _LIST_PAGE:
            return out
        offset += _LIST_PAGE


def delete_storage_objects(admin_db: Any, athlete_id: str, user_id: str) -> dict[str, int]:
    """Remove the account's files: activity streams, chat uploads and "Download my data"
    exports. Best effort per bucket; returns bucket -> objects removed (-1 when the
    bucket failed)."""
    out: dict[str, int] = {}
    targets = []
    if athlete_id and "/" not in athlete_id:  # never list a bucket root or someone else's folder
        targets.append((STREAMS_BUCKET, athlete_id))
    if user_id and "/" not in user_id:
        targets.append((UPLOADS_BUCKET, f"coach/{user_id}"))
        targets.append((EXPORTS_BUCKET, user_id))
    for bucket_id, prefix in targets:
        try:
            bucket = admin_db.storage.from_(bucket_id)
            paths = _list_object_paths(bucket, prefix)
            for i in range(0, len(paths), _REMOVE_CHUNK):
                bucket.remove(paths[i : i + _REMOVE_CHUNK])
            out[bucket_id] = len(paths)
        except Exception as e:  # noqa: BLE001
            logger.warning("account deletion: %s cleanup failed for athlete_id=%s: %s", bucket_id, athlete_id, e, exc_info=True)
            out[bucket_id] = -1
    return out


async def clear_account_caches(athlete_id: str, user_id: str) -> int:
    """Drop every Redis key carrying the athlete id (state, profile, zones, body, detail,
    streams, coach progress, plan-import counts, rate limits) and this process's caches.
    Never raises; returns the number of Redis keys deleted."""
    from app import dependencies
    from app.core.redis import get_redis

    dependencies._athlete_ids.pop(user_id, None)
    dependencies._trial_expiry_written.discard(user_id)
    await dependencies.invalidate_user_config(user_id)
    if athlete_id:
        from app.services.time_utils import invalidate_timezone_offset

        await invalidate_timezone_offset(athlete_id)
    try:
        from app.services.ai_coach import invalidate_context_cache

        invalidate_context_cache(athlete_id)
    except Exception:  # noqa: BLE001
        logger.warning("account deletion: coach context cache clear failed", exc_info=True)
    r = get_redis()
    if r is None or not athlete_id:
        return 0
    deleted = 0
    try:
        batch: list[str] = []
        async for key in r.scan_iter(match=f"*{athlete_id}*", count=500):
            batch.append(key)
            if len(batch) >= 500:
                deleted += await r.delete(*batch)
                batch = []
        if batch:
            deleted += await r.delete(*batch)
    except Exception as e:  # noqa: BLE001 - keys expire on their TTLs anyway
        logger.warning("account deletion: cache cleanup failed for athlete_id=%s: %s", athlete_id, e, exc_info=True)
    return deleted


# --- provider deregistration hooks and retries ----------------------------------------------
#
# revoke_provider_grants (above) revokes WHOOP, Strava and Garmin in place. Another provider plugs in with register_provider_hook():
#
#   register_provider_hook(ProviderHook(
#       provider="acme",
#       deregister=acme_deregister,        # (admin_db, athlete_id) -> True / False / None
#       snapshot=acme_retry_payload,       # (admin_db, athlete_id) -> dict | None, read
#                                          #   before the account is gone
#       retry=acme_retry,                  # (payload) -> True when done (or never possible)
#   ))
#
# deregister_providers() runs revoke_provider_grants and then every hook's deregister. A
# provider that answered False (down, 5xx, timeout) gets a provider_revoke job in
# account_cleanup_jobs holding its snapshot, and services/cleanup_queue.py calls its retry
# until it succeeds or the job runs out of attempts: deleting the account never waits on a
# third party. A hook with deregister=None only adds snapshot / retry for a provider that
# revoke_provider_grants already handles (WHOOP, Strava and Garmin, below).

DeregisterFn = Callable[[Any, str], Awaitable["bool | None"]]
SnapshotFn = Callable[[Any, str], Awaitable["dict[str, Any] | None"]]
RetryFn = Callable[[dict[str, Any]], Awaitable[bool]]


@dataclass(frozen=True)
class ProviderHook:
    provider: str
    deregister: DeregisterFn | None = None
    snapshot: SnapshotFn | None = None
    retry: RetryFn | None = None


_PROVIDER_HOOKS: dict[str, ProviderHook] = {}


def register_provider_hook(hook: ProviderHook) -> None:
    """Add (or replace) the deregistration hook for ``hook.provider``."""
    _PROVIDER_HOOKS[hook.provider] = hook


def provider_hook(provider: str) -> ProviderHook | None:
    return _PROVIDER_HOOKS.get(provider)


async def deregister_providers(admin_db: Any, athlete_id: str) -> dict[str, bool]:
    """Revoke every provider grant before the account is deleted; queue a retry for each
    one that failed. Never raises. Returns provider -> revoked now."""
    from app.services import cleanup_queue

    try:
        out = dict(await revoke_provider_grants(admin_db, athlete_id))
    except Exception:  # noqa: BLE001
        logger.warning("account deletion: provider revocation failed athlete_id=%s", athlete_id, exc_info=True)
        out = {}
    for name, hook in list(_PROVIDER_HOOKS.items()):
        if hook.deregister is None or name in out:
            continue
        try:
            result = await hook.deregister(admin_db, athlete_id)
        except Exception as e:  # noqa: BLE001
            logger.warning("account deletion: %s deregistration failed athlete_id=%s: %s", name, athlete_id, type(e).__name__)
            result = False
        if result is not None:
            out[name] = bool(result)
    # revoke_provider_grants returns {} when it couldn't read the tokens: a provider with
    # a token still stored and no result was not revoked, so it's queued like a failure.
    for name, hook in _PROVIDER_HOOKS.items():
        if hook.deregister is None and name not in out and hook.snapshot is not None:
            out_missing = await _snapshot_or_none(hook, admin_db, athlete_id)
            if out_missing:
                out[name] = False
    for name, ok in out.items():
        if ok:
            continue
        hook = _PROVIDER_HOOKS.get(name)
        if hook is None or hook.snapshot is None or hook.retry is None:
            logger.warning("account deletion: %s revoke failed and has no retry hook athlete_id=%s", name, athlete_id)
            continue
        try:
            payload = await hook.snapshot(admin_db, athlete_id)
        except Exception as e:  # noqa: BLE001
            logger.warning("account deletion: %s retry snapshot failed athlete_id=%s: %s", name, athlete_id, type(e).__name__)
            payload = None
        if payload:
            await asyncio.to_thread(cleanup_queue.enqueue_provider_revoke, admin_db, name, payload)
    return out


async def _snapshot_or_none(hook: ProviderHook, admin_db: Any, athlete_id: str) -> dict[str, Any] | None:
    try:
        return await hook.snapshot(admin_db, athlete_id) if hook.snapshot else None
    except Exception:  # noqa: BLE001
        return None


def _oauth_snapshot_sync(admin_db: Any, athlete_id: str, provider: str) -> dict[str, Any] | None:
    """The provider's stored token row, tokens still Fernet-encrypted (as stored), for a
    retry job. The row id and provider user id let the retry tell a later re-link apart
    (cleanup_queue skips the revoke then, so it can't cut the new connection)."""
    res = (
        admin_db.table("oauth_tokens")
        .select("id,external_user_id,access_token,refresh_token")
        .eq("athlete_id", athlete_id)
        .eq("provider", provider)
        .limit(1)
        .execute()
    )
    rows = getattr(res, "data", None) or []
    if not rows or not rows[0].get("access_token"):
        return None
    row = rows[0]
    out = {k: row[k] for k in ("access_token", "refresh_token") if row.get(k)}
    out["athlete_id"] = athlete_id
    if row.get("id"):
        out["token_row_id"] = str(row["id"])
    if row.get("external_user_id"):
        out["external_user_id"] = str(row["external_user_id"])
    return out


def _decrypt(value: Any) -> str | None:
    from app.services.token_crypto import decrypt_token

    if not value:
        return None
    try:
        return decrypt_token(str(value))
    except Exception:  # noqa: BLE001 — a key rotated away; nothing left to call with
        logger.warning("provider revoke retry: token no longer decrypts")
        return None


async def revoke_whoop_token(access_token: str, refresh_token: str | None = None) -> bool:
    """DELETE WHOOP's user/access grant. True when revoked, or when the token is dead and
    can't be refreshed (WHOOP no longer honours it, so there is nothing left to revoke).
    False when WHOOP is down / erroring (retry later)."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.delete(_whoop_revoke_url(), headers={"Authorization": f"Bearer {access_token}"})
        if resp.status_code < 300:
            return True
        if resp.status_code != 401:
            logger.warning("WHOOP revoke returned HTTP %s", resp.status_code)
            return False
    if not refresh_token:
        return True
    from fastapi import HTTPException

    from app.services import whoop

    try:
        fresh = await whoop.refresh_oauth_token(refresh_token)
    except HTTPException as e:
        # 400/401: the refresh token is dead too, so the grant can't be used by anyone.
        return e.status_code in (400, 401)
    except Exception:  # noqa: BLE001
        return False
    new_token = (fresh or {}).get("access_token")
    if not new_token:
        return True
    return await revoke_whoop_token(new_token, None)


async def revoke_strava_token(access_token: str) -> bool:
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(STRAVA_DEAUTHORIZE_URL, data={"access_token": access_token})
    # 401: the token is already invalid (revoked or expired); nothing more we can do.
    return resp.status_code < 300 or resp.status_code == 401


async def _whoop_snapshot(admin_db: Any, athlete_id: str) -> dict[str, Any] | None:
    return await asyncio.to_thread(_oauth_snapshot_sync, admin_db, athlete_id, "whoop")


async def _strava_snapshot(admin_db: Any, athlete_id: str) -> dict[str, Any] | None:
    return await asyncio.to_thread(_oauth_snapshot_sync, admin_db, athlete_id, "strava")


async def _whoop_retry(payload: dict[str, Any]) -> bool:
    token = _decrypt(payload.get("access_token"))
    if not token:
        return True  # nothing usable left to call WHOOP with
    return await revoke_whoop_token(token, _decrypt(payload.get("refresh_token")))


async def _strava_retry(payload: dict[str, Any]) -> bool:
    token = _decrypt(payload.get("access_token"))
    if not token:
        return True
    return await revoke_strava_token(token)


async def _garmin_snapshot(admin_db: Any, athlete_id: str) -> dict[str, Any] | None:
    """Only an official (OAuth2) Garmin row has a registration to delete; a credential
    session has nothing to revoke."""
    from app.services import garmin_official

    def _read() -> dict[str, Any] | None:
        res = (
            admin_db.table("oauth_tokens")
            .select("auth_method,connection_id,consented_at")
            .eq("athlete_id", athlete_id)
            .eq("provider", garmin_official.PROVIDER)
            .limit(1)
            .execute()
        )
        rows = getattr(res, "data", None) or []
        if not rows or rows[0].get("auth_method") != garmin_official.AUTH_METHOD_OAUTH2:
            return None
        snap = _oauth_snapshot_sync(admin_db, athlete_id, garmin_official.PROVIDER)
        if snap is not None:
            # The connection generation: a reconnect keeps the token row (same id) but gets
            # a new connection_id, and the retry must then leave the new registration alone
            # (cleanup_queue._relinked_sync).
            snap["connection_id"] = rows[0].get("connection_id")
            snap["consented_at"] = rows[0].get("consented_at")
        return snap

    return await asyncio.to_thread(_read)


async def revoke_garmin_registration(
    access_token: str | None,
    refresh_token: str | None,
    on_rotate: Callable[[dict[str, Any]], None] | None = None,
) -> bool:
    """Retry of Garmin's DELETE user/registration with stored tokens (the token row may be
    gone). True when Garmin confirmed it, or when the refresh token gets ``invalid_grant``
    (the grant is already gone). False to try again later (Garmin down, client/config
    error). Garmin rotates the refresh token on every refresh: ``on_rotate`` gets the new
    token fields so the caller can keep them for the next try (else that try would spend
    the old, already-used refresh token and wrongly read ``invalid_grant`` as done)."""
    from app.services import garmin_official

    if access_token:
        try:
            if await garmin_official.delete_registration(access_token):
                return True
            return False
        except garmin_official.GarminAccessRefused:
            pass  # stale access token: refresh below
    if not refresh_token:
        return not access_token  # nothing usable left at all
    try:
        fresh = await garmin_official.refresh_tokens(refresh_token)
    except garmin_official.GarminTokenRevoked:
        return True
    except Exception:  # noqa: BLE001 - config error or Garmin down: retry later
        return False
    token = fresh.get("access_token")
    if on_rotate is not None:
        on_rotate(garmin_official.token_fields(fresh, refresh_token) if token else {"refresh_token": fresh.get("refresh_token") or refresh_token})
    if not token:
        return False
    try:
        return await garmin_official.delete_registration(token)
    except garmin_official.GarminAccessRefused:
        return False


async def _garmin_retry(payload: dict[str, Any]) -> bool:
    access, refresh = _decrypt(payload.get("access_token")), _decrypt(payload.get("refresh_token"))
    if not access and not refresh:
        return True  # nothing usable left to call Garmin with
    def _keep(fields: dict[str, Any]) -> None:
        # The job payload is stored again when the job retries (cleanup_queue._finish_sync).
        for col in ("access_token", "refresh_token"):
            if fields.get(col):
                payload[col] = encrypt_token(fields[col])

    return await revoke_garmin_registration(access, refresh, on_rotate=_keep)


register_provider_hook(ProviderHook("whoop", snapshot=_whoop_snapshot, retry=_whoop_retry))
register_provider_hook(ProviderHook("strava", snapshot=_strava_snapshot, retry=_strava_retry))
# Garmin's deregistration runs in revoke_provider_grants (_deregister_garmin); this adds the
# queued retry (Garmin requires the registration to be deleted when the account is).
register_provider_hook(ProviderHook("garmin", snapshot=_garmin_snapshot, retry=_garmin_retry))


# --- Resend contact and storage, with retries -------------------------------------------------


async def delete_resend_contact(admin_db: Any, email: str | None) -> bool:
    """Remove the account's address from the Resend audience; queue a retry if Resend is
    down. Never raises. True when removed now (or nothing to remove)."""
    from app.services import cleanup_queue
    from app.services.resend_service import delete_marketing_contact

    if not email:
        return True
    if await delete_marketing_contact(email):
        return True
    await asyncio.to_thread(cleanup_queue.enqueue_resend_delete, admin_db, email)
    return False


def delete_storage_objects_or_queue(admin_db: Any, athlete_id: str, user_id: str) -> dict[str, int]:
    """delete_storage_objects, queueing a retry when any bucket failed. Never raises."""
    from app.services import cleanup_queue

    removed = delete_storage_objects(admin_db, athlete_id, user_id)
    failed = sorted(b for b, n in removed.items() if n < 0)
    if failed:
        cleanup_queue.enqueue_storage_cleanup(admin_db, athlete_id, user_id, failed)
    return removed
