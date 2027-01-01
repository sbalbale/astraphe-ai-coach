"""Retry queue for account clean-up a third party can block (``account_cleanup_jobs``).

Deleting an account or unlinking a provider must succeed even when Storage, Resend, WHOOP
or Garmin is down. The part that failed is queued here and retried by
``cleanup_loop`` (started at API startup on every replica; jobs are claimed with
``FOR UPDATE SKIP LOCKED`` in ``claim_account_cleanup_jobs``, so replicas don't collide).

Kinds (``payload``):

* ``storage`` — ``{athlete_id, user_id, buckets}``: remove the account's files.
* ``resend_contact`` — ``{action: "delete", email}`` after account deletion, or
  ``{action: "email_change", user_id, old_email, new_email}`` (queued by a trigger on
  ``auth.users`` when the address changes).
* ``provider_revoke`` — ``{provider, ...}``: the provider's ``ProviderHook.retry`` gets the
  payload (for WHOOP / Strava / Garmin the encrypted tokens, as they were stored).
* ``garmin_lifecycle`` — ``{key, entries, received_at}``: only drained here. An earlier
  build of the Garmin cutover queued lifecycle notifications in this table; they now go to
  ``garmin_webhook_jobs`` (garmin_official_jobs), which replicas on the previous release
  never read. Rows of this kind still here are run the same way.

A job is deleted when it succeeds, and also after ``MAX_ATTEMPTS`` (logged at ERROR), so
no address or token stays in the table for long. Failures back off exponentially.

A kind this build doesn't know (queued by a newer release during a rolling deploy) is
left alone: its claim is released without counting an attempt and it is looked at again
after ``UNKNOWN_KIND_DELAY_S``, so the release that knows it can run it. (The previous
release deleted such jobs as done, which is why new Garmin work has its own table.)
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

TABLE = "account_cleanup_jobs"
CLAIM_RPC = "claim_account_cleanup_jobs"
MAX_ATTEMPTS = 15  # 5 min doubling to a day: about a week of retries
BASE_DELAY_S = 300
MAX_DELAY_S = 24 * 3600
LOOP_INTERVAL_S = 300
CLAIM_BATCH = 20
LEASE_S = 600
FIRST_REVOKE_DELAY_S = 60
UNKNOWN_KIND_DELAY_S = 3600


def backoff_seconds(attempts: int) -> int:
    """Delay before the next try after ``attempts`` failed tries (1-based)."""
    return int(min(MAX_DELAY_S, BASE_DELAY_S * (2 ** max(0, attempts - 1))))


def _enqueue(db: Any, kind: str, payload: dict[str, Any], *, next_attempt_at: str | None = None) -> bool:
    row: dict[str, Any] = {"kind": kind, "payload": payload}
    if next_attempt_at:
        row["next_attempt_at"] = next_attempt_at
    try:
        db.table(TABLE).insert(row).execute()
        return True
    except Exception as e:  # noqa: BLE001 — e.g. the migration isn't applied yet
        logger.error("[cleanup_queue] couldn't queue %s job: %s", kind, type(e).__name__, exc_info=True)
        return False


def enqueue_storage_cleanup(db: Any, athlete_id: str, user_id: str, buckets: list[str]) -> bool:
    return _enqueue(db, "storage", {"athlete_id": athlete_id, "user_id": user_id, "buckets": list(buckets)})


def enqueue_resend_delete(db: Any, email: str) -> bool:
    return _enqueue(db, "resend_contact", {"action": "delete", "email": email})


def enqueue_provider_revoke(db: Any, provider: str, payload: dict[str, Any]) -> bool:
    # First try after a short delay, once the unlink / deletion that queued it has finished
    # deleting the token row (the re-link check in _run_provider_revoke reads that table).
    first = datetime.now(timezone.utc) + timedelta(seconds=FIRST_REVOKE_DELAY_S)
    return _enqueue(
        db, "provider_revoke", {**payload, "provider": provider}, next_attempt_at=first.isoformat()
    )


# --- handlers: True = done (delete the job), False = try again later ------------------------


async def _run_storage(db: Any, payload: dict[str, Any]) -> bool:
    from app.services.account_deletion import delete_storage_objects

    athlete_id = str(payload.get("athlete_id") or "")
    user_id = str(payload.get("user_id") or "")
    removed = await asyncio.to_thread(delete_storage_objects, db, athlete_id, user_id)
    return all(n >= 0 for n in removed.values())


def _marketing_opt_in_sync(db: Any, user_id: str) -> bool:
    res = (
        db.table("athletes").select("privacy_settings").eq("user_id", user_id).limit(1).execute()
    )
    rows = getattr(res, "data", None) or []
    settings = (rows[0].get("privacy_settings") if rows else None) or {}
    return bool(isinstance(settings, dict) and settings.get("marketing"))


async def _run_resend(db: Any, payload: dict[str, Any]) -> bool:
    from app.services import resend_service

    action = payload.get("action")
    if action == "delete":
        return await resend_service.delete_marketing_contact(str(payload.get("email") or ""))
    if action == "email_change":
        user_id = str(payload.get("user_id") or "")
        subscribed = bool(user_id) and await asyncio.to_thread(_marketing_opt_in_sync, db, user_id)
        return await resend_service.change_marketing_contact_email(
            str(payload.get("old_email") or ""), payload.get("new_email"), subscribed
        )
    logger.warning("[cleanup_queue] unknown resend action %r; dropping job", action)
    return True


def _relinked_sync(db: Any, payload: dict[str, Any]) -> bool:
    """True when the person linked this provider again after the unlink / deletion that
    queued the job: a token row for the same athlete or the same provider account that
    isn't the one the job was queued for. Revoking then would cut the new connection
    (WHOOP and Strava revoke the whole app grant, not one token)."""
    provider = str(payload.get("provider") or "")
    original = payload.get("token_row_id")
    rows: list[dict[str, Any]] = []
    for col in ("athlete_id", "external_user_id"):
        val = payload.get(col)
        if not val:
            continue
        res = db.table("oauth_tokens").select("id").eq("provider", provider).eq(col, str(val)).execute()
        rows.extend(getattr(res, "data", None) or [])
    if any(str(r.get("id")) != str(original) for r in rows):
        return True
    return _new_connection_generation_sync(db, payload)


def _new_connection_generation_sync(db: Any, payload: dict[str, Any]) -> bool:
    """Official Garmin: a reconnect re-uses the athlete's token row (same id) with a new
    ``connection_id`` (and ``consented_at``). A snapshot that recorded the generation is
    stale once the athlete's official row carries another one. No row (the account was
    deleted, or the connection is gone): not relinked, the revoke goes ahead."""
    if "connection_id" not in payload and "consented_at" not in payload:
        return False  # queued before generations were recorded
    athlete_id = payload.get("athlete_id")
    if not athlete_id:
        return False
    from app.services import garmin_official

    res = (
        db.table("oauth_tokens")
        .select("connection_id,consented_at,auth_method")
        .eq("provider", str(payload.get("provider") or ""))
        .eq("athlete_id", str(athlete_id))
        .execute()
    )
    for row in getattr(res, "data", None) or []:
        if row.get("auth_method") != garmin_official.AUTH_METHOD_OAUTH2:
            continue
        if row.get("connection_id") != payload.get("connection_id"):
            return True
        if row.get("connection_id") is None and row.get("consented_at") != payload.get("consented_at"):
            return True  # legacy rows without a generation: the consent time tells them apart
    return False


async def _run_provider_revoke(db: Any, payload: dict[str, Any]) -> bool:
    from app.services.account_deletion import provider_hook

    provider = str(payload.get("provider") or "")
    hook = provider_hook(provider)
    if hook is None or hook.retry is None:
        logger.warning("[cleanup_queue] no retry hook for provider %r; dropping job", provider)
        return True
    if await asyncio.to_thread(_relinked_sync, db, payload):
        logger.info("[cleanup_queue] %s was linked again; dropping the old revoke", provider)
        return True
    return bool(await hook.retry(payload))


async def _run_garmin_lifecycle(db: Any, payload: dict[str, Any]) -> bool:
    """A lifecycle job queued here by an earlier build (see the module docstring). Raises
    when it must be retried."""
    from app.services import garmin_official_jobs

    entries = [e for e in (payload.get("entries") or []) if isinstance(e, dict)]
    await garmin_official_jobs.run_lifecycle(db, payload.get("key"), entries, payload.get("received_at"))
    return True


_HANDLERS = {
    "storage": _run_storage,
    "resend_contact": _run_resend,
    "provider_revoke": _run_provider_revoke,
    "garmin_lifecycle": _run_garmin_lifecycle,
}


async def _run_job(db: Any, job: dict[str, Any]) -> bool:
    handler = _HANDLERS[str(job.get("kind"))]
    payload = dict(job.get("payload") or {})
    # A handler may update its payload (e.g. Garmin rotates the refresh token on every
    # refresh); _finish_sync stores the updated payload when the job is retried.
    job["_payload"] = payload
    return await handler(db, payload)


def _release_unknown_sync(db: Any, job: dict[str, Any]) -> str:
    """Give a job of an unknown kind back untouched: undo the claim's attempt and look
    again later (a newer release running next to this one owns it)."""
    logger.warning("[cleanup_queue] unknown job kind %r; leaving job %s alone", job.get("kind"), job.get("id"))
    nxt = datetime.now(timezone.utc) + timedelta(seconds=UNKNOWN_KIND_DELAY_S)
    db.table(TABLE).update(
        {"attempts": max(0, int(job.get("attempts") or 0) - 1), "next_attempt_at": nxt.isoformat()}
    ).eq("id", job["id"]).execute()
    return "skipped"


def _finish_sync(db: Any, job: dict[str, Any], ok: bool, error: str | None) -> str:
    job_id = job["id"]
    attempts = int(job.get("attempts") or 0)
    if ok:
        db.table(TABLE).delete().eq("id", job_id).execute()
        return "done"
    if attempts >= MAX_ATTEMPTS:
        # Gives up and drops the row: it may hold an email address or a token.
        logger.error(
            "[cleanup_queue] giving up on %s job %s after %s attempts: %s",
            job.get("kind"), job_id, attempts, error,
        )
        db.table(TABLE).delete().eq("id", job_id).execute()
        return "gave_up"
    nxt = datetime.now(timezone.utc) + timedelta(seconds=backoff_seconds(attempts))
    update: dict[str, Any] = {"next_attempt_at": nxt.isoformat(), "last_error": (error or "failed")[:500]}
    new_payload = job.get("_payload")
    if new_payload is not None and new_payload != (job.get("payload") or {}):
        update["payload"] = new_payload
    db.table(TABLE).update(update).eq("id", job_id).execute()
    return "retry"


async def process_due_jobs(db: Any, limit: int = CLAIM_BATCH) -> dict[str, int]:
    """Claim and run due jobs once. Returns counts by outcome."""
    res = await asyncio.to_thread(
        db.rpc(CLAIM_RPC, {"p_limit": limit, "p_lease_seconds": LEASE_S}).execute
    )
    jobs = getattr(res, "data", None) or []
    counts = {"done": 0, "retry": 0, "gave_up": 0, "skipped": 0}
    for job in jobs:
        if not isinstance(job, dict) or not job.get("id"):
            continue
        if str(job.get("kind")) not in _HANDLERS:
            try:
                counts[await asyncio.to_thread(_release_unknown_sync, db, job)] += 1
            except Exception:  # noqa: BLE001 - the lease runs out; still never deleted
                logger.warning("[cleanup_queue] couldn't release job %s", job.get("id"), exc_info=True)
            continue
        error: str | None = None
        try:
            ok = await _run_job(db, job)
        except Exception as e:  # noqa: BLE001
            ok, error = False, type(e).__name__
            logger.warning("[cleanup_queue] %s job %s failed", job.get("kind"), job.get("id"), exc_info=True)
        try:
            outcome = await asyncio.to_thread(_finish_sync, db, job, ok, error)
            counts[outcome] += 1
        except Exception:  # noqa: BLE001 — the lease expires and the job runs again
            logger.warning("[cleanup_queue] couldn't record job %s outcome", job.get("id"), exc_info=True)
    return counts


async def cleanup_loop() -> None:
    """Long-running task started at FastAPI startup."""
    from app.core.metrics import loop_iteration
    from app.dependencies import get_admin_db

    while True:
        try:
            with loop_iteration("account_cleanup"):
                counts = await process_due_jobs(get_admin_db())
            if any(counts.values()):
                logger.info("[cleanup_queue] %s", counts)
        except Exception:  # noqa: BLE001 — e.g. the migration isn't applied yet
            logger.warning("[cleanup_queue] loop iteration failed", exc_info=True)
        await asyncio.sleep(LOOP_INTERVAL_S)
