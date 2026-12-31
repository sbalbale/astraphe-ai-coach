"""
Proactive OAuth token refresh background task.

Runs every 30 minutes and refreshes any WHOOP tokens that will expire within
the next 10 minutes. This prevents the reactive-refresh race condition where
simultaneous webhook requests both try to rotate an expired token.

astraphe-api runs multiple replicas (2, as of the 2026-07-03 k3s migration),
and this loop runs independently in-process in each one with no shared
scheduler. Two replicas can therefore wake up and see the same "expiring
soon" row at once. Each refresh first takes an atomic DB-level claim
(a conditional UPDATE on oauth_tokens.refresh_lock_expires_at) before calling
the provider, so only one replica ever calls WHOOP's refresh endpoint for a
given token at a time — calling it twice concurrently for the same
refresh_token risks tripping the provider's reuse-detection and having it
permanently revoke the grant (this is what happened 2026-07-04).
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from app.core.log_config import log_context
from app.core.metrics import loop_iteration
from app.dependencies import get_admin_db
from app.services import whoop
from app.services.token_crypto import decrypt_oauth_row, encrypt_oauth_fields

_REFRESH_INTERVAL_SEC = 30 * 60   # check every 30 minutes
_EXPIRY_BUFFER_SEC    = 10 * 60   # refresh when < 10 minutes remain
_LOCK_DURATION_SEC    = 5 * 60    # claim duration; generous vs. a single HTTP round trip

logger = logging.getLogger(__name__)


def token_expires_at(token_data: dict) -> str | None:
    """Return an ISO-8601 UTC timestamp for when this token expires, or None."""
    expires_in = token_data.get("expires_in")
    try:
        secs = int(expires_in)
    except (TypeError, ValueError):  # expected: provider omitted/garbled expires_in
        return None
    return (datetime.now(timezone.utc) + timedelta(seconds=secs)).isoformat()


async def _refresh_expiring_whoop_tokens() -> None:
    db = get_admin_db()  # service-role key so RLS doesn't block cross-athlete reads
    cutoff = (datetime.now(timezone.utc) + timedelta(seconds=_EXPIRY_BUFFER_SEC)).isoformat()
    try:
        res = (
            await asyncio.to_thread(
                db.table("oauth_tokens")
                .select("id,athlete_id,external_user_id,access_token,refresh_token,expires_at")
                .eq("provider", "whoop")
                .not_.is_("refresh_token", "null")
                .lte("expires_at", cutoff)
                .execute
            )
        )
        rows = [decrypt_oauth_row(r) for r in (res.data or [])]
    except Exception:
        logger.warning("[token_refresh] failed to query expiring tokens", exc_info=True)
        return

    if not rows:
        return

    logger.info("[token_refresh] found %d expiring WHOOP token(s)", len(rows))
    for row in rows:
        with log_context(athlete_id=row.get("athlete_id")):
            if not row.get("refresh_token"):
                # Decrypt failed under the current key (rotated/corrupted) — skip
                # rather than call WHOOP's refresh endpoint with a bad value.
                logger.warning("[token_refresh] undecryptable refresh_token; skipping")
                continue
            try:
                token_data = await claim_and_refresh_whoop_token(
                    db, row["athlete_id"], row["refresh_token"]
                )
                if token_data is None:
                    logger.info("[token_refresh] skipping — another replica holds the lock")
                else:
                    logger.info("[token_refresh] refreshed token")
            except Exception:
                logger.warning("[token_refresh] failed to refresh token", exc_info=True)


async def claim_and_refresh_whoop_token(db, athlete_id: str, refresh_token: str) -> dict | None:
    """
    Atomically claim the refresh lock for this athlete's WHOOP token, then
    refresh and persist it. Shared by the proactive sweep loop above and any
    reactive refresh path (e.g. whoop_backfill._ensure_valid_whoop_access_token)
    so that no two replicas ever call WHOOP's refresh endpoint for the same
    refresh_token concurrently (see module docstring — this is what caused
    the permanent WHOOP grant revocation on 2026-07-04).

    Returns the new token_data dict from WHOOP, or None if another replica
    currently holds the lock (it is refreshing this token right now — callers
    that need a token immediately should poll the DB briefly rather than
    calling this again straight away).
    """
    now = datetime.now(timezone.utc)
    lock_until = (now + timedelta(seconds=_LOCK_DURATION_SEC)).isoformat()

    # Atomic claim: the WHERE clause is evaluated by Postgres against the
    # row's current state at UPDATE time, so this is race-free even though
    # we never issued a SELECT ... FOR UPDATE.
    claim = (
        await asyncio.to_thread(
            db.table("oauth_tokens")
            .update({"refresh_lock_expires_at": lock_until})
            .eq("athlete_id", athlete_id)
            .eq("provider", "whoop")
            .lt("refresh_lock_expires_at", now.isoformat())
            .execute
        )
    )
    if not claim.data:
        return None

    try:
        token_data = await whoop.refresh_oauth_token(refresh_token)
    except Exception:
        # Release the lock early so a retry (this or another replica) doesn't
        # have to wait out the full claim duration.
        await asyncio.to_thread(
            db.table("oauth_tokens").update(
                {"refresh_lock_expires_at": now.isoformat()}
            ).eq("athlete_id", athlete_id).eq("provider", "whoop").execute
        )
        raise

    new_access = token_data.get("access_token")
    new_refresh = token_data.get("refresh_token") or refresh_token
    new_expires = token_expires_at(token_data)
    update: dict = {
        "refresh_lock_expires_at": now.isoformat(),  # release immediately, no need to hold it
    }
    if new_access:
        update["access_token"] = new_access
    update["refresh_token"] = new_refresh
    if new_expires:
        update["expires_at"] = new_expires
    await asyncio.to_thread(db.table("oauth_tokens").update(encrypt_oauth_fields(update)).eq("athlete_id", athlete_id).eq("provider", "whoop").execute)
    return token_data


async def _refresh_expiring_garmin_tokens() -> None:
    """Official Garmin (OAuth2) tokens: see garmin_official.refresh_expiring_tokens."""
    from app.services import garmin_official

    if not garmin_official.is_configured():
        return
    try:
        refreshed = await garmin_official.refresh_expiring_tokens(get_admin_db())
        if refreshed:
            logger.info("[token_refresh] refreshed %d Garmin token(s)", refreshed)
    except Exception:
        logger.warning("[token_refresh] Garmin sweep failed", exc_info=True)


async def token_refresh_loop() -> None:
    """Long-running asyncio task started at FastAPI startup."""
    while True:
        try:
            with loop_iteration("token_refresh"):
                await _refresh_expiring_whoop_tokens()
                await _refresh_expiring_garmin_tokens()
        except Exception:
            logger.exception("[token_refresh] unexpected error in refresh loop")
        await asyncio.sleep(_REFRESH_INTERVAL_SEC)
