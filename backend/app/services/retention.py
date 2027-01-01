"""Daily retention job: deletes or strips data the service no longer needs.

* Push tokens a push service has rejected as gone (FCM 404 UNREGISTERED, web push
  404/410; ``push_tokens.invalid_at``, set in app.services.push), and tokens no device has
  re-registered for ``RETENTION_PUSH_TOKEN_STALE_DAYS`` (the app re-registers on every
  launch, so these belong to uninstalled apps or abandoned browsers).
* GoTrue audit log entries (sign-up/sign-in events with IP addresses) older than
  ``RETENTION_AUTH_AUDIT_DAYS``.
* Location fields (start/end coordinates, map polyline, city/state/country) in stored
  raw provider payloads (``workouts.raw_strava_payload``, ``activity_laps.raw_lap``).
  Routes shown in the app come from ``activity_streams`` and are not touched.
* "Download my data" exports (``account_export_jobs``, bucket ``account-exports``): files
  of exports past their 7-day expiry are removed and the rows marked expired, jobs a dead
  pod left in progress are failed, and rows are deleted 30 days after expiry
  (``account_export_jobs.prune_account_exports``).

The SQL work is done by service-role-only functions from migration
20261231221855_retention_minimization.sql. ``retention_loop`` checks once an hour; a Redis
key claimed per UTC day lets one replica run the day's pass (without Redis every replica
runs it, which is harmless: every step is idempotent). Each step is independent, so one
failing step doesn't stop the rest.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from app.core.executors import run_long_blocking
from app.core.metrics import loop_iteration

logger = logging.getLogger(__name__)

CHECK_SECONDS = 3600
CLAIM_TTL_SECONDS = 26 * 3600
STRIP_BATCH = 2000
STRIP_TABLES = ("workouts", "activity_laps")
# Upper bound on strip batches per table per day, so a first pass over a large backlog
# can't hold the long-work pool for long; the rest is picked up the next day.
STRIP_MAX_BATCHES = 25

# UTC day this process last ran (or saw claimed) the pass: without Redis, or with Redis
# down, the hourly check would otherwise run it every hour.
_last_day: Optional[str] = None


def _claim_key(day: str) -> str:
    from app.config import settings

    return f"retention:daily:{settings.APP_ENV}:{day}"


def claim_day(day: str) -> bool:
    """True when this replica should run today's pass (it claimed the key, or Redis is
    not configured or not reachable)."""
    try:
        from app.core.redis import get_sync_redis

        r = get_sync_redis()
        if r is None:
            return True
        return bool(r.set(_claim_key(day), "1", nx=True, ex=CLAIM_TTL_SECONDS))
    except Exception:
        logger.warning("[retention] daily claim unavailable; running without it", exc_info=True)
        return True


def release_day(day: str) -> None:
    """Give the day back after a failed pass so the next hourly check retries it."""
    try:
        from app.core.redis import get_sync_redis

        r = get_sync_redis()
        if r is not None:
            r.delete(_claim_key(day))
    except Exception:
        logger.warning("[retention] releasing daily claim failed", exc_info=True)


def prune_push_tokens(db: Any, now: datetime, stale_days: int) -> int:
    gone = db.table("push_tokens").delete().not_.is_("invalid_at", "null").execute()
    removed = len(gone.data or [])
    if stale_days > 0:
        cutoff = (now - timedelta(days=stale_days)).isoformat()
        stale = db.table("push_tokens").delete().lt("updated_at", cutoff).execute()
        removed += len(stale.data or [])
    return removed


def prune_auth_audit_log(db: Any, days: int) -> int:
    res = db.rpc("retention_prune_auth_audit_log", {"p_days": int(days)}).execute()
    return int(res.data or 0)


def strip_raw_payload_locations(db: Any) -> int:
    """Rows rewritten across both tables. Each table is walked by id (the function returns
    the cursor), so rows with nothing to strip are passed over, not re-read every batch."""
    total = 0
    for table in STRIP_TABLES:
        after: Optional[str] = None
        for _ in range(STRIP_MAX_BATCHES):
            res = db.rpc(
                "retention_strip_raw_payload_locations",
                {"p_table": table, "p_after": after, "p_limit": STRIP_BATCH},
            ).execute()
            out = res.data or {}
            total += int(out.get("changed") or 0)
            after = out.get("last_id")
            if not after:
                break
    return total


def prune_account_exports(db: Any, now: datetime) -> int:
    from app.services.account_export_jobs import prune_account_exports as prune

    return prune(db, now)


def run_retention(db: Any, now: Optional[datetime] = None) -> dict[str, Optional[int]]:
    """One pass. Returns rows affected per step (None for a step that failed)."""
    from app.config import settings

    now = now or datetime.now(timezone.utc)
    steps = {
        "push_tokens": lambda: prune_push_tokens(db, now, settings.RETENTION_PUSH_TOKEN_STALE_DAYS),
        "auth_audit_log": lambda: prune_auth_audit_log(db, settings.RETENTION_AUTH_AUDIT_DAYS),
        "raw_payload_locations": lambda: strip_raw_payload_locations(db),
        "account_exports": lambda: prune_account_exports(db, now),
    }
    out: dict[str, Optional[int]] = {}
    for name, step in steps.items():
        try:
            out[name] = step()
        except Exception:
            logger.exception("[retention] step %s failed", name)
            out[name] = None
    logger.info("[retention] pass done: %s", out)
    return out


def run_daily(now: Optional[datetime] = None) -> bool:
    """run_retention once per UTC day across replicas. True when this call ran it."""
    from app.dependencies import get_admin_db

    global _last_day
    now = now or datetime.now(timezone.utc)
    day = now.date().isoformat()
    if _last_day == day:
        return False
    if not claim_day(day):
        _last_day = day  # another replica has today's pass
        return False
    try:
        run_retention(get_admin_db(), now)
    except Exception:
        release_day(day)
        raise
    _last_day = day
    # A step that failed (already logged) is retried with tomorrow's pass, not hourly.
    return True


async def retention_loop() -> None:
    await asyncio.sleep(120)  # let startup finish
    while True:
        try:
            with loop_iteration("retention"):
                await run_long_blocking(run_daily)
        except Exception:
            logger.exception("[retention] pass failed")
        await asyncio.sleep(CHECK_SECONDS)
