"""Revoke third-party grants before an account is deleted."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

from app.services.token_crypto import decrypt_oauth_row

logger = logging.getLogger(__name__)

STRAVA_DEAUTHORIZE_URL = "https://www.strava.com/oauth/deauthorize"


def _whoop_revoke_url() -> str:
    from app.services.whoop import _v2_base

    return f"{_v2_base()}/user/access"


async def revoke_provider_grants(admin_db: Any, athlete_id: str) -> dict[str, bool]:
    """
    Best effort: tell WHOOP, Strava and Garmin (official connection) to drop Astraphe's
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
    """Remove the account's files: activity streams and chat uploads. Best effort per
    bucket; returns bucket -> objects removed (-1 when the bucket failed)."""
    out: dict[str, int] = {}
    targets = []
    if athlete_id and "/" not in athlete_id:  # never list a bucket root or someone else's folder
        targets.append((STREAMS_BUCKET, athlete_id))
    if user_id and "/" not in user_id:
        targets.append((UPLOADS_BUCKET, f"coach/{user_id}"))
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
