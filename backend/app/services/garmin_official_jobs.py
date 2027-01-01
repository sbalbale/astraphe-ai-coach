"""Background work for the official Garmin (push/ping) integration.

* **Webhook jobs.** Every Garmin notification (data push/ping on the data URL, or a
  deregistration / permission change on the lifecycle URLs) is stored in
  ``garmin_webhook_jobs`` before the webhook answers 200, then processed in the background
  (``run_webhook_job_now``). If that run fails or the replica restarts, ``webhook_jobs_tick``
  (every replica, ``FOR UPDATE SKIP LOCKED``) claims the job once its lease runs out and
  retries what is left. A job is deleted when done; a data body is then remembered in
  Redis for ``WEBHOOK_DONE_TTL_S`` so Garmin's redelivery of it is skipped.
  Its own table, not ``account_cleanup_jobs``: replicas running the previous release
  delete any account_cleanup_jobs kind they don't know.
* **Delayed jobs** in the same table (inserted with a future ``next_attempt_at``, claimed
  the same way): the second pass of every Garmin purge (``purge_followup``, about five
  minutes later, for a write that was in flight during the purge) and the debrief of a
  device activity whose details / file never came (``debrief``, two minutes later). A kind
  this code doesn't know is left queued, never deleted.
* **Activity file downloads.** One client-wide download budget per minute, shared by every
  replica through Redis (this process only, without Redis): ``acquire_file_download_slot``.
* **Activity file retries.** An activity file ping whose activity isn't stored yet, or whose
  download failed for a passing reason, is kept and retried until its callback URL expires
  (``FILE_CALLBACK_TTL_S``). Callback URLs are single use, so a file is downloaded only once
  its workout exists. The queue lives in Redis (a sorted set of due times plus a hash of
  entries), in process memory without Redis. A replica claims a due entry with a lease
  (``FILE_CLAIM_LEASE_S``) and deletes it only on a final outcome, so a restart mid-retry
  loses nothing.
* **Daily PMC.** Official connections get data only when the athlete syncs a device, so on
  a rest day nothing pushes and CTL / ATL would stop at the last workout. Hourly, each
  official athlete whose PMC ends before their local today is rebuilt (the credential poll
  did the same on every pass).

Limits and URL lifetimes: see Garmin developer docs (private).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import time
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any

from app.core.redis import get_redis

logger = logging.getLogger(__name__)

FILE_DOWNLOADS_PER_MINUTE = 50
FILE_CALLBACK_TTL_S = 24 * 3600
# Retry schedule for a kept activity file (seconds after each attempt); the last step repeats.
FILE_RETRY_DELAYS_S = (20, 60, 180, 600, 1800, 3600)
# Stop this far before the callback URL expires: a download started later could see 410.
FILE_TTL_MARGIN_S = 120
FILE_RETRY_BATCH = 20
# A replica retrying a kept file holds it this long (longer than one retry can take: the
# download budget wait, the download and its retries). The entry stays in Redis meanwhile,
# so if that replica dies mid-retry another one picks it up once the lease runs out.
FILE_CLAIM_LEASE_S = 15 * 60

JOBS_TICK_S = 20.0
PMC_CHECK_INTERVAL_S = 3600.0

_DUE_KEY = "garmin:actfile:due"
_ITEMS_KEY = "garmin:actfile:items"
_CLAIM_KEY = "garmin:actfile:claim:{key}"
_SLOT_KEY = "garmin:actfile:dl:{window}"
_PMC_CLAIM_KEY = "garmin:pmc_daily:{hour}"

# Fallbacks when Redis isn't configured (or errors): this process only.
_local_queue: dict[str, tuple[float, dict[str, Any]]] = {}
_local_downloads: deque[float] = deque()


# --------------------------------------------------------------------------
# Download budget
# --------------------------------------------------------------------------

def _take_local_slot(now: float) -> bool:
    while _local_downloads and _local_downloads[0] <= now - 60:
        _local_downloads.popleft()
    if len(_local_downloads) >= FILE_DOWNLOADS_PER_MINUTE:
        return False
    _local_downloads.append(now)
    return True


async def _take_slot(now: float) -> bool:
    r = get_redis()
    if r is not None:
        key = _SLOT_KEY.format(window=int(now // 60))
        try:
            n = await r.incr(key)
            if n == 1:
                await r.expire(key, 120)
            return int(n) <= FILE_DOWNLOADS_PER_MINUTE
        except Exception:  # noqa: BLE001 - degrade to the in-process budget
            logger.warning("[garmin.files] download budget: Redis unavailable; counting in process", exc_info=True)
    return _take_local_slot(now)


async def acquire_file_download_slot(max_wait_s: float = 65.0) -> bool:
    """Wait for a slot in the per-minute activity file download budget. False when none
    frees up within ``max_wait_s`` (the caller keeps the file for a retry instead)."""
    deadline = time.monotonic() + max_wait_s
    while True:
        now = time.time()
        if await _take_slot(now):
            return True
        wait = (int(now // 60) + 1) * 60 - now + random.uniform(0.0, 1.0)
        if time.monotonic() + wait > deadline:
            return False
        await asyncio.sleep(wait)


# --------------------------------------------------------------------------
# Kept activity files
# --------------------------------------------------------------------------

def _entry_key(entry: dict[str, Any]) -> str:
    sid = entry.get("summaryId")
    if sid:
        return str(sid)
    return f"{entry.get('userId')}:{entry.get('activityId')}:{entry.get('fileType')}"


async def enqueue_activity_file(
    entry: dict[str, Any], *, first_seen: float | None = None, attempts: int = 0, connection_id: Any = None
) -> bool:
    """Keep an activity file ping for a later try. False (dropped) once its callback URL
    would have expired by the next try. ``connection_id``: the connection generation it
    was received on; the retry drops it once that connection is gone."""
    now = time.time()
    first_seen = float(first_seen or now)
    due = now + FILE_RETRY_DELAYS_S[min(attempts, len(FILE_RETRY_DELAYS_S) - 1)]
    if due >= first_seen + FILE_CALLBACK_TTL_S - FILE_TTL_MARGIN_S:
        logger.info("[garmin.files] activity file expired before it could be stored summary_id=%s", entry.get("summaryId"))
        return False
    key = _entry_key(entry)
    item = {"entry": entry, "first_seen": first_seen, "attempts": attempts + 1, "connection_id": connection_id}
    r = get_redis()
    if r is not None:
        try:
            await r.hset(_ITEMS_KEY, key, json.dumps(item))
            await r.zadd(_DUE_KEY, {key: due})
            return True
        except Exception:  # noqa: BLE001 - degrade to the in-process queue
            logger.warning("[garmin.files] queue: Redis unavailable; keeping in process", exc_info=True)
    _local_queue[key] = (due, item)
    return True


async def _take_due(now: float, limit: int = FILE_RETRY_BATCH) -> list[dict[str, Any]]:
    """Due entries, each claimed by exactly one replica. A Redis entry is claimed with a
    lease, not removed: a claim key (SET NX, expires after FILE_CLAIM_LEASE_S) and its due
    time pushed past the lease. It stays queued until _settle records the retry's outcome,
    so a replica that restarts mid-retry loses nothing. Redis items carry ``_redis_key``."""
    items: list[dict[str, Any]] = []
    r = get_redis()
    if r is not None:
        try:
            keys = await r.zrangebyscore(_DUE_KEY, 0, now, start=0, num=limit)
            for key in keys or []:
                claim = _CLAIM_KEY.format(key=key)
                if not await r.set(claim, "1", nx=True, ex=FILE_CLAIM_LEASE_S):
                    continue  # another replica holds it
                # Still due? (Another replica may have settled it between our read and claim.)
                score = await r.zscore(_DUE_KEY, key)
                if score is None or float(score) > now:
                    await r.delete(claim)
                    continue
                await r.zadd(_DUE_KEY, {key: now + FILE_CLAIM_LEASE_S})
                raw = await r.hget(_ITEMS_KEY, key)
                if not raw:
                    await r.zrem(_DUE_KEY, key)
                    await r.delete(claim)
                    continue
                items.append({**json.loads(raw), "_redis_key": key})
        except Exception:  # noqa: BLE001 - the entries stay for the next tick
            logger.warning("[garmin.files] queue read failed", exc_info=True)
    for key, (due, item) in list(_local_queue.items()):
        if due <= now and len(items) < limit * 2:
            _local_queue.pop(key, None)
            items.append(item)
    return items


async def _settle(item: dict[str, Any], *, keep: bool) -> None:
    """After a retry of a claimed Redis entry: release the claim (kept: enqueue_activity_file
    already rescheduled it) or delete the entry (a final outcome, or expired)."""
    key = item.get("_redis_key")
    r = get_redis()
    if not key or r is None:
        return
    try:
        if not keep:
            await r.zrem(_DUE_KEY, key)
            await r.hdel(_ITEMS_KEY, key)
        await r.delete(_CLAIM_KEY.format(key=key))
    except Exception:  # noqa: BLE001 - the lease runs out and the entry is retried (or dropped then)
        logger.warning("[garmin.files] queue settle failed", exc_info=True)


async def activity_file_retry_tick(db: Any) -> int:
    """Retry the kept activity files that are due. Returns how many were tried."""
    from app.services import garmin_official_ingest as ingest

    items = await _take_due(time.time())
    for item in items:
        entry = item.get("entry") or {}
        # Kept before generations existed: None, which matches only a legacy connection.
        connection_id = item.get("connection_id")
        try:
            outcome = await ingest.retry_activity_file(db, entry, connection_id)
        except Exception as exc:  # noqa: BLE001 - one bad entry must not stop the rest
            logger.warning(
                "[garmin.files] retry failed summary_id=%s error=%s", entry.get("summaryId"), type(exc).__name__
            )
            outcome = ingest.FILE_RETRY
        kept = False
        if outcome in (ingest.FILE_WAIT, ingest.FILE_RETRY):
            kept = await enqueue_activity_file(
                entry, first_seen=item.get("first_seen"), attempts=int(item.get("attempts") or 1),
                connection_id=connection_id,
            )
        await _settle(item, keep=kept)
    return len(items)


# --------------------------------------------------------------------------
# Webhook jobs (garmin_webhook_jobs)
# --------------------------------------------------------------------------

WEBHOOK_TABLE = "garmin_webhook_jobs"
WEBHOOK_CLAIM_RPC = "claim_garmin_webhook_jobs"
WEBHOOK_LEASE_S = 600  # a claimed (or just received) job isn't run again for this long
WEBHOOK_CLAIM_BATCH = 10
KIND_NOTIFICATION = "notification"  # {"body": <notification>, "received_at"}
KIND_LIFECYCLE = "lifecycle"  # {"key", "entries", "received_at"}
# Delayed jobs (inserted with next_attempt_at in the future; migration 20270101200400):
# the second pass of a Garmin purge (garmin_official.enqueue_purge_followup) and
# the post-workout debrief fallback for a device activity whose details / file never came.
KIND_PURGE_FOLLOWUP = "purge_followup"  # {"athlete_id", "connection_id", "since", "activities", "health", "reason"}
KIND_DEBRIEF = "debrief"  # {"athlete_id", "workout_id"}
KNOWN_KINDS = frozenset({KIND_NOTIFICATION, KIND_LIFECYCLE, KIND_PURGE_FOLLOWUP, KIND_DEBRIEF})
# Retry schedule per kind: (first delay s, max delay s, attempts). Data: about six hours.
# Lifecycle events and purges decide what must be deleted: about a week, like
# account_cleanup_jobs. A debrief never raises; a retry is only for a crash mid-run.
_WEBHOOK_RETRY = {
    KIND_NOTIFICATION: (60, 2 * 3600, 8),
    KIND_LIFECYCLE: (300, 24 * 3600, 15),
    KIND_PURGE_FOLLOWUP: (300, 24 * 3600, 15),
    KIND_DEBRIEF: (60, 600, 3),
}
# A device activity's debrief waits this long for its details / file (which send it at
# once); then this job sends it anyway.
DEBRIEF_FALLBACK_DELAY_S = 120
# Same Redis key as the previous release's receipt-time dedupe, so the two recognise each
# other's bodies during a rolling deploy. Set here only once a body's job is done.
WEBHOOK_DONE_TTL_S = 7 * 24 * 3600
_DONE_KEY = "garmin_webhook_seen:{digest}"
# Returned by enqueue_webhook_job for a body whose job is already queued.
ALREADY_QUEUED = "already_queued"
LIFECYCLE_KEYS = ("deregistrations", "userPermissionsChange")
# Fields kept from a lifecycle entry (never a token, even if one is sent).
_LIFECYCLE_ENTRY_FIELDS = ("userId", "permissions", "summaryId", "changeTimeInSeconds")


def body_digest(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


async def webhook_body_done(digest: str) -> bool:
    """True when a body with this digest was fully processed recently (or accepted by the
    previous release). False without Redis or on a Redis error: processing is idempotent."""
    r = get_redis()
    if r is None:
        return False
    try:
        return bool(await r.exists(_DONE_KEY.format(digest=digest)))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[garmin.webhook] done check skipped (redis error): %s", type(exc).__name__)
        return False


async def _mark_body_done(digest: str) -> None:
    r = get_redis()
    if r is None:
        return
    try:
        await r.set(_DONE_KEY.format(digest=digest), "1", ex=WEBHOOK_DONE_TTL_S)
    except Exception as exc:  # noqa: BLE001 - a redelivery is then processed again (idempotent)
        logger.warning("[garmin.webhook] couldn't record a done body (redis error): %s", type(exc).__name__)


def _is_unique_violation(exc: Exception) -> bool:
    msg = str(exc)
    return "23505" in msg or "duplicate key" in msg


def _clean_lifecycle_entries(entries: list[Any]) -> list[dict[str, Any]]:
    return [{k: e[k] for k in _LIFECYCLE_ENTRY_FIELDS if k in e} for e in entries if isinstance(e, dict)]


def _clean_body(body: dict[str, Any]) -> dict[str, Any]:
    out = dict(body)
    for key in LIFECYCLE_KEYS:
        if isinstance(out.get(key), list):
            out[key] = _clean_lifecycle_entries(out[key])
    return out


def enqueue_webhook_job(
    db: Any, kind: str, payload: dict[str, Any], *, dedupe_key: str | None = None,
    delay_s: float | None = None,
) -> dict[str, Any] | str | None:
    """Store a notification before it is acknowledged. Returns the stored job (hand it to
    ``run_webhook_job_now``), ALREADY_QUEUED when a job for the same body (``dedupe_key``)
    is still queued, or None when it couldn't be stored (the caller must not acknowledge
    it as done). The job's first retry waits a full lease: the webhook's own background
    run normally finishes (and deletes it) first. ``delay_s``: a delayed job, first run by
    ``webhook_jobs_tick`` once this many seconds have passed (not run now)."""
    wait = WEBHOOK_LEASE_S if delay_s is None else max(0.0, float(delay_s))
    row: dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "kind": kind,
        # received_at: a retry after the user reconnected must leave the new connection alone.
        "payload": {**payload, "received_at": datetime.now(timezone.utc).isoformat()},
        "next_attempt_at": (datetime.now(timezone.utc) + timedelta(seconds=wait)).isoformat(),
    }
    if dedupe_key:
        row["dedupe_key"] = dedupe_key
    try:
        db.table(WEBHOOK_TABLE).insert(row).execute()
        return {**row, "attempts": 0}
    except Exception as exc:  # noqa: BLE001
        if dedupe_key and _is_unique_violation(exc):
            return ALREADY_QUEUED
        logger.error("[garmin.webhook] couldn't store %s job: %s", kind, type(exc).__name__, exc_info=True)
        return None


def enqueue_notification(db: Any, body: dict[str, Any], digest: str) -> dict[str, Any] | str | None:
    """A data-URL notification body (summaries and/or lifecycle events)."""
    return enqueue_webhook_job(db, KIND_NOTIFICATION, {"body": _clean_body(body)}, dedupe_key=digest)


def enqueue_lifecycle(db: Any, key: str, entries: list[dict[str, Any]]) -> dict[str, Any] | None:
    """A lifecycle-URL notification (deregistrations / userPermissionsChange)."""
    job = enqueue_webhook_job(db, KIND_LIFECYCLE, {"key": key, "entries": _clean_lifecycle_entries(entries)})
    return job if isinstance(job, dict) else None


def enqueue_debrief(db: Any, athlete_id: str, workout_id: str) -> bool:
    """Queue the delayed debrief of a device activity (kind debrief, due in
    DEBRIEF_FALLBACK_DELAY_S). One per workout while queued. False when it couldn't be
    stored (the caller falls back to an in-process timer)."""
    job = enqueue_webhook_job(
        db, KIND_DEBRIEF, {"athlete_id": athlete_id, "workout_id": str(workout_id)},
        dedupe_key=f"debrief:{athlete_id}:{workout_id}", delay_s=DEBRIEF_FALLBACK_DELAY_S,
    )
    return job is not None


async def _run_debrief(db: Any, payload: dict[str, Any]) -> None:
    """post_workout_debrief claims each workout once (notification_log), so this is a no-op
    when the details / file already sent it, or on a second run. It never raises."""
    from app.services.coach_notifications import post_workout_debrief

    athlete_id, workout_id = payload.get("athlete_id"), payload.get("workout_id")
    if athlete_id and workout_id:
        await post_workout_debrief(db, str(athlete_id), str(workout_id))


async def run_lifecycle(db: Any, key: Any, entries: list[dict[str, Any]], received_at: Any = None) -> None:
    """Run one lifecycle event list. Raises when it must be retried."""
    from app.services import garmin_official

    if key == "deregistrations":
        await garmin_official.handle_deregistrations(db, entries, received_at=received_at)
    elif key == "userPermissionsChange":
        await garmin_official.handle_permission_changes(db, entries, received_at=received_at)
    else:
        logger.warning("[garmin.webhook] unknown lifecycle key %r; ignored", key)


async def _run_notification(db: Any, payload: dict[str, Any]) -> dict[str, Any] | None:
    """Process a data-URL body. Returns the payload of what is left to retry, or None when
    done. Account events go first, so data for a connection that was just removed finds it
    gone (the ingest re-checks the connection before each write)."""
    from app.services import garmin_official_ingest as ingest

    body = payload.get("body") if isinstance(payload.get("body"), dict) else {}
    received_at = payload.get("received_at")
    left: dict[str, Any] = {}
    for key in LIFECYCLE_KEYS:
        entries = [e for e in (body.get(key) or []) if isinstance(e, dict)] if isinstance(body.get(key), list) else []
        if not entries:
            continue
        try:
            await run_lifecycle(db, key, entries, received_at)
        except Exception as exc:  # noqa: BLE001 - retried
            logger.warning("[garmin.webhook] %s failed; will retry error=%s", key, type(exc).__name__)
            left[key] = entries
    data = {k: v for k, v in body.items() if k not in LIFECYCLE_KEYS}
    if ingest.summary_types_in(data):
        failed: dict[str, list[dict[str, Any]]] = {}
        await ingest.process_notification(data, db, failed=failed)
        left.update(failed)
    if not left:
        return None
    return {**payload, "body": left}


async def _run_webhook_job(db: Any, job: dict[str, Any]) -> dict[str, Any] | None:
    """Run a job. None = done; else the payload still to do (raises count as the whole job)."""
    payload = dict(job.get("payload") or {})
    kind = job.get("kind")
    if kind == KIND_NOTIFICATION:
        return await _run_notification(db, payload)
    if kind == KIND_LIFECYCLE:
        entries = [e for e in (payload.get("entries") or []) if isinstance(e, dict)]
        await run_lifecycle(db, payload.get("key"), entries, payload.get("received_at"))
        return None
    if kind == KIND_PURGE_FOLLOWUP:
        from app.services import garmin_official

        await garmin_official.run_purge_followup(db, payload)
        return None
    if kind == KIND_DEBRIEF:
        await _run_debrief(db, payload)
        return None
    raise AssertionError(f"unhandled job kind {kind!r}")  # _run_and_finish filters kinds


def _webhook_backoff_s(kind: Any, attempts: int) -> int:
    base, cap, _ = _WEBHOOK_RETRY.get(str(kind), _WEBHOOK_RETRY[KIND_NOTIFICATION])
    return int(min(cap, base * (2 ** max(0, attempts - 1))))


def _finish_webhook_job_sync(
    db: Any, job: dict[str, Any], left: dict[str, Any] | None, error: str | None
) -> str:
    """Record a run: delete when done (or out of attempts), else reschedule with what is left."""
    job_id = job["id"]
    if left is None and error is None:
        db.table(WEBHOOK_TABLE).delete().eq("id", job_id).execute()
        return "done"
    attempts = int(job.get("attempts") or 0)
    _, _, max_attempts = _WEBHOOK_RETRY.get(str(job.get("kind")), _WEBHOOK_RETRY[KIND_NOTIFICATION])
    if attempts >= max_attempts:
        logger.error(
            "[garmin.webhook] giving up on %s job %s after %s attempts: %s",
            job.get("kind"), job_id, attempts, error or "entries still failing",
        )
        db.table(WEBHOOK_TABLE).delete().eq("id", job_id).execute()
        return "gave_up"
    # The webhook's own run counts as the first attempt.
    nxt = datetime.now(timezone.utc) + timedelta(seconds=_webhook_backoff_s(job.get("kind"), max(1, attempts)))
    update: dict[str, Any] = {"next_attempt_at": nxt.isoformat(), "last_error": (error or "entries failed")[:500]}
    if left is not None:
        update["payload"] = left
    db.table(WEBHOOK_TABLE).update(update).eq("id", job_id).execute()
    return "retry"


async def _run_and_finish(db: Any, job: dict[str, Any]) -> str:
    if job.get("kind") not in KNOWN_KINDS:
        # A kind from a newer release: leave it queued (the claim leased it) for a replica
        # that knows it, rather than delete work this code can't do.
        logger.warning("[garmin.webhook] unknown job kind %r; left queued", job.get("kind"))
        return "unknown"
    left: dict[str, Any] | None = None
    error: str | None = None
    try:
        left = await _run_webhook_job(db, job)
    except Exception as exc:  # noqa: BLE001
        error = type(exc).__name__
        logger.warning("[garmin.webhook] %s job %s failed", job.get("kind"), job.get("id"), exc_info=True)
    try:
        outcome = await asyncio.to_thread(_finish_webhook_job_sync, db, job, left, error)
    except Exception:  # noqa: BLE001 - the lease runs out and the job runs again
        logger.warning("[garmin.webhook] couldn't record job %s outcome", job.get("id"), exc_info=True)
        return "unknown"
    digest = job.get("dedupe_key")
    if outcome == "done" and digest:
        await _mark_body_done(str(digest))
    return outcome


async def run_webhook_job_now(db: Any, job: dict[str, Any]) -> str:
    """The webhook's background run of the job it just stored (enqueue_* result). Never
    raises; whatever isn't done stays queued for webhook_jobs_tick."""
    try:
        return await _run_and_finish(db, dict(job))
    except Exception:  # noqa: BLE001
        logger.warning("[garmin.webhook] background run failed; job %s will retry", job.get("id"), exc_info=True)
        return "unknown"


async def webhook_jobs_tick(db: Any, limit: int = WEBHOOK_CLAIM_BATCH) -> dict[str, int]:
    """Claim and run the webhook jobs that are due. Returns counts by outcome."""
    res = await asyncio.to_thread(
        db.rpc(WEBHOOK_CLAIM_RPC, {"p_limit": limit, "p_lease_seconds": WEBHOOK_LEASE_S}).execute
    )
    counts = {"done": 0, "retry": 0, "gave_up": 0, "unknown": 0}
    for job in getattr(res, "data", None) or []:
        if not isinstance(job, dict) or not job.get("id"):
            continue
        counts[await _run_and_finish(db, job)] += 1
    return counts


# --------------------------------------------------------------------------
# Daily PMC for official connections
# --------------------------------------------------------------------------

async def _claim_pmc_hour() -> bool:
    """One replica per hour runs the PMC check (every replica, without Redis: a second
    rebuild finds the PMC current and writes nothing)."""
    r = get_redis()
    if r is None:
        return True
    try:
        return bool(await r.set(_PMC_CLAIM_KEY.format(hour=int(time.time() // 3600)), "1", nx=True, ex=3500))
    except Exception:  # noqa: BLE001
        logger.warning("[garmin.pmc] claim failed; running anyway", exc_info=True)
        return True


async def pmc_daily_tick(db: Any) -> int:
    """Rebuild the PMC of each official Garmin athlete whose PMC ends before their local
    today. Returns how many were rebuilt."""
    from app.services import garmin as garmin_svc
    from app.services.processing import recalculate_tss_history

    res = await asyncio.to_thread(
        db.table("oauth_tokens").select("athlete_id").eq("provider", "garmin").eq("auth_method", "oauth2").execute
    )
    athlete_ids = sorted({r["athlete_id"] for r in (getattr(res, "data", None) or []) if r.get("athlete_id")})
    rebuilt = 0
    for athlete_id in athlete_ids:
        try:
            offset = await asyncio.to_thread(garmin_svc._athlete_offset_min, db, athlete_id)
            if await asyncio.to_thread(garmin_svc._pmc_behind_local_today, db, athlete_id, offset):
                await asyncio.to_thread(recalculate_tss_history, athlete_id, db)
                rebuilt += 1
        except Exception as exc:  # noqa: BLE001 - next athlete
            logger.warning("[garmin.pmc] daily rebuild failed athlete_id=%s error=%s", athlete_id, type(exc).__name__)
    return rebuilt


async def official_jobs_loop() -> None:
    """Long-running task started at FastAPI startup (main.py): webhook jobs and kept
    activity files every JOBS_TICK_S, the PMC check hourly."""
    from app.core.metrics import loop_iteration
    from app.dependencies import get_admin_db

    last_pmc = float("-inf")
    while True:
        try:
            with loop_iteration("garmin_official_jobs"):
                db = get_admin_db()
                try:
                    counts = await webhook_jobs_tick(db)
                    if any(counts.values()):
                        logger.info("[garmin.webhook] jobs %s", counts)
                except Exception as exc:  # noqa: BLE001 - e.g. the migration isn't applied yet
                    logger.warning("[garmin.webhook] jobs tick failed: %s", type(exc).__name__)
                await activity_file_retry_tick(db)
                if time.monotonic() - last_pmc >= PMC_CHECK_INTERVAL_S:
                    last_pmc = time.monotonic()
                    if await _claim_pmc_hour():
                        rebuilt = await pmc_daily_tick(db)
                        if rebuilt:
                            logger.info("[garmin.pmc] daily rebuild athletes=%d", rebuilt)
        except Exception as exc:  # noqa: BLE001
            logger.exception("[garmin.jobs] tick failed: %s", exc)
        await asyncio.sleep(JOBS_TICK_S)
