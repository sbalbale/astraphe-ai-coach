""""Download my data" (access and portability rights).

POST /v1/account/export queues an export that is emailed as a link (what the app uses);
GET /v1/account/export/{job_id}/download returns a short-lived URL for it. See
app/services/account_export_jobs.py. The older GET /v1/account/export, which streams the
zip in the response, is deprecated but kept for API clients.
"""

from __future__ import annotations

import asyncio
import logging
import queue
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, AsyncIterator

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from app.dependencies import (
    _rate_limiter,
    get_admin_db,
    get_current_athlete,
    get_recently_authenticated_user,
    get_user_db,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/account", tags=["Account"])

# Exports per account per day. Counted only once the fresh sign-in check has passed (a
# "confirm it's you" round trip doesn't use one up) and a build slot is free, and given
# back if the server fails to build it.
EXPORT_LIMIT = 2
EXPORT_WINDOW_SECONDS = 24 * 3600
EXPORT_LIMIT_DETAIL = "You can download your data twice a day. Try again tomorrow."
# Exports built at once by this process: each one reads every table and stored file.
_build_slots = asyncio.Semaphore(2)
# Bytes per chunk sent to the client, and chunks buffered ahead of a slow client.
_CHUNK = 64 * 1024
_QUEUE_CHUNKS = 64
_POLL_SECONDS = 1.0
# A builder whose output nobody has taken for this long gives up (the response was
# never iterated, e.g. the client left before the body started).
_STALL_SECONDS = 300.0
# How long a request waits for a free build slot before a 503.
_SLOT_WAIT_SECONDS = 20.0

_DONE = object()


class _Cancelled(Exception):
    """The client went away; stop building."""


class _Failed:
    def __init__(self, exc: BaseException):
        self.exc = exc


class _QueueWriter:
    """Write-only, non-seekable file object for zipfile: buffers into _CHUNK pieces and
    hands them to the response through a bounded queue (backpressure on the builder)."""

    def __init__(self, q: "queue.Queue[Any]", cancelled: threading.Event):
        self._q = q
        self._cancelled = cancelled
        self._buf = bytearray()

    def _put(self, item: Any) -> None:
        import time

        deadline = time.monotonic() + _STALL_SECONDS
        while True:
            if self._cancelled.is_set() or time.monotonic() > deadline:
                raise _Cancelled()
            try:
                self._q.put(item, timeout=_POLL_SECONDS)
                return
            except queue.Full:
                continue

    def write(self, b: Any) -> int:
        self._buf += b
        while len(self._buf) >= _CHUNK:
            self._put(bytes(self._buf[:_CHUNK]))
            del self._buf[:_CHUNK]
        return len(b)

    def flush(self) -> None:
        pass

    def finish(self) -> None:
        if self._buf:
            self._put(bytes(self._buf))
            self._buf.clear()
        self._put(_DONE)


def _start_build(
    admin_db: Any, athlete_id: str, auth_user: Any, on_exit: Any
) -> tuple["queue.Queue[Any]", threading.Event]:
    """Run write_export on its own thread; ``on_exit`` is called on the event loop when
    the thread ends, however it ends (done, failed, cancelled or stalled)."""
    from app.services.account_export import write_export

    loop = asyncio.get_running_loop()
    q: "queue.Queue[Any]" = queue.Queue(maxsize=_QUEUE_CHUNKS)
    cancelled = threading.Event()
    writer = _QueueWriter(q, cancelled)

    def _run() -> None:
        try:
            manifest = write_export(writer, admin_db, athlete_id, auth_user)
            logger.info(
                "[account.export] built athlete_id=%s tables=%s omitted=%s",
                athlete_id, sum(manifest.get("tables", {}).values()), len(manifest.get("omitted") or []),
            )
            writer.finish()
        except _Cancelled:
            logger.info("[account.export] client went away athlete_id=%s", athlete_id)
        except BaseException as e:  # noqa: BLE001 - handed to the response side
            logger.exception("[account.export] build failed athlete_id=%s", athlete_id)
            try:
                writer._put(_Failed(e))
            except _Cancelled:
                pass
        finally:
            try:
                loop.call_soon_threadsafe(on_exit)
            except RuntimeError:  # the loop has closed (shutdown): nothing left to wake
                pass

    threading.Thread(target=_run, name="account-export", daemon=True).start()
    return q, cancelled


async def _next(q: "queue.Queue[Any]") -> Any:
    while True:
        try:
            return await asyncio.to_thread(q.get, True, _POLL_SECONDS)
        except queue.Empty:
            continue


@router.get("/export", deprecated=True)
async def export_account_data(
    athlete_id: str = Depends(get_current_athlete),
    auth_user = Depends(get_recently_authenticated_user),
    db = Depends(get_user_db),
    admin_db = Depends(get_admin_db),
):
    """
    Deprecated: use POST /v1/account/export (emailed link) and
    GET /v1/account/export/{job_id}/download. Kept for API clients.

    A zip of everything stored for this account: every athlete table as JSON, stored
    files (workout streams, coach photos), the account identity, and the third parties
    that receive data (recipients.json). See app/services/account_export.py.

    Same fresh sign-in rule as account deletion: the session must be live and signed in
    within the last 10 minutes, else 401 with REAUTH_REQUIRED_DETAIL and the app asks
    the person to confirm it's them. Limited to EXPORT_LIMIT per day. Not Premium- or
    consent-gated: a person can always get their own data.

    The zip streams while it's built, so a large account doesn't hit a proxy's
    time-to-first-byte limit. A failure before the first chunk is a 500; a failure after
    it aborts the transfer (the zip's central directory is written last, so a cut-off
    file doesn't open as if complete).
    """
    res = await asyncio.to_thread(
        db.table("athletes").select("user_id").eq("id", athlete_id).maybe_single().execute
    )
    if not res or not res.data:
        raise HTTPException(status_code=404, detail="Athlete not found")
    if res.data.get("user_id") != auth_user.id:
        raise HTTPException(status_code=403, detail="Couldn't confirm this account. Sign in again.")

    # A build slot first, so a request that only waits never spends a daily export.
    try:
        await asyncio.wait_for(_build_slots.acquire(), timeout=_SLOT_WAIT_SECONDS)
    except asyncio.TimeoutError:
        raise HTTPException(status_code=503, detail="Lots of people are downloading their data. Try again in a few minutes.")
    limit_key = f"{athlete_id}:account_export"
    try:
        await _rate_limiter.require(
            key=limit_key, limit=EXPORT_LIMIT, window_seconds=EXPORT_WINDOW_SECONDS, detail=EXPORT_LIMIT_DETAIL,
        )
    except BaseException:
        _build_slots.release()
        raise

    # From here the slot is released when the builder thread ends, which it always does
    # (see _STALL_SECONDS). The daily count is given back only when the server failed;
    # a client that drops the connection has used its export (otherwise reading all but
    # the last chunk, over and over, would bypass the limit).
    q, cancelled = _start_build(admin_db, athlete_id, auth_user, _build_slots.release)
    try:
        first = await _next(q)
    except BaseException:
        cancelled.set()
        raise
    if isinstance(first, _Failed):
        await _rate_limiter.refund(limit_key)
        raise HTTPException(status_code=500, detail="Couldn't prepare your data. Try again later.")

    async def _body() -> AsyncIterator[bytes]:
        try:
            item = first
            while item is not _DONE:
                if isinstance(item, _Failed):
                    await _rate_limiter.refund(limit_key)
                    raise RuntimeError("account export failed mid-stream") from item.exc
                yield item
                item = await _next(q)
        finally:
            cancelled.set()

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return StreamingResponse(
        _body(),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="astraphe-data-{stamp}.zip"',
            "Cache-Control": "no-store",
        },
    )


# ---------------------------------------------------------------------------
# Emailed export (what the app uses)
# ---------------------------------------------------------------------------

# Requests per account per day, a backstop behind the one-a-day rule in
# account_export_jobs.create_job (failed exports don't count there, so this caps retries).
EMAIL_EXPORT_LIMIT = 5
EMAIL_EXPORT_LIMIT_DETAIL = "Too many requests for your data today. Try again tomorrow."
IN_PROGRESS_DETAIL = "We're already putting your data together. We'll email you when it's ready."
DOWNLOAD_LIMIT = 30
DOWNLOAD_WINDOW_SECONDS = 3600


def _too_soon_detail(next_at: datetime) -> str:
    when = next_at.astimezone(timezone.utc).strftime("%B %-d at %-I:%M %p UTC")
    return (
        "You've already asked for your data in the last 24 hours. Use the link in that email, "
        f"or ask again after {when}."
    )


async def _owner_user_id(db: Any, athlete_id: str) -> str:
    res = await asyncio.to_thread(
        db.table("athletes").select("user_id").eq("id", athlete_id).maybe_single().execute
    )
    user_id = (res.data or {}).get("user_id") if res else None
    if not user_id:
        raise HTTPException(status_code=404, detail="Athlete not found")
    return str(user_id)


@router.post("/export", status_code=202)
async def request_account_export(
    athlete_id: str = Depends(get_current_athlete),
    auth_user = Depends(get_recently_authenticated_user),
    db = Depends(get_user_db),
    admin_db = Depends(get_admin_db),
):
    """
    Queue "Download my data": the export is built in the background and the account's
    email gets a link to the app (no data in the email). 202 {"status": "queued",
    "job_id": ...}.

    Same fresh sign-in rule as the streaming GET (401 with REAUTH_REQUIRED_DETAIL when
    the session signed in too long ago). 409 while an export is queued or running; 429
    when one was requested in the last 24 hours and didn't fail, or after
    EMAIL_EXPORT_LIMIT requests in a day. Not Premium- or consent-gated.
    """
    from app.services import account_export_jobs as jobs
    from app.services.background import spawn

    user_id = await _owner_user_id(db, athlete_id)
    if user_id != auth_user.id:
        raise HTTPException(status_code=403, detail="Couldn't confirm this account. Sign in again.")
    if not getattr(auth_user, "email", None):
        raise HTTPException(status_code=400, detail="Your account has no email address to send the link to.")

    limit_key = f"{athlete_id}:account_export_email"
    await _rate_limiter.require(
        key=limit_key, limit=EMAIL_EXPORT_LIMIT, window_seconds=EXPORT_WINDOW_SECONDS, detail=EMAIL_EXPORT_LIMIT_DETAIL,
    )
    try:
        job = await asyncio.to_thread(jobs.create_job, admin_db, user_id)
    except jobs.ExportInProgress:
        await _rate_limiter.refund(limit_key)
        raise HTTPException(status_code=409, detail=IN_PROGRESS_DETAIL)
    except jobs.ExportTooSoon as e:
        await _rate_limiter.refund(limit_key)
        raise HTTPException(status_code=429, detail=_too_soon_detail(e.next_at))
    except Exception:
        await _rate_limiter.refund(limit_key)
        logger.exception("[account.export] couldn't queue an export athlete_id=%s", athlete_id)
        raise HTTPException(status_code=500, detail="Couldn't start preparing your data. Try again later.")

    spawn(jobs.run_job(admin_db, job, athlete_id, auth_user), name="account-export-email")
    logger.info("[account.export] queued job_id=%s athlete_id=%s", job["id"], athlete_id)
    return JSONResponse(status_code=202, content={"status": "queued", "job_id": str(job["id"])})


@router.get("/export/{job_id}/download")
async def download_account_export(
    job_id: uuid.UUID,
    athlete_id: str = Depends(get_current_athlete),
    admin_db = Depends(get_admin_db),
):
    """
    A signed Storage URL for a finished export (valid about 5 minutes, served as a
    download): {"url", "expires_in", "filename", "expires_at"}. Any signed-in session of
    the account that requested it works (no fresh sign-in). 404 when there's no such
    export for this account, 409 while it's still being prepared, 410 once it has
    expired (7 days after it was requested) or if it failed.
    """
    from app.services import account_export_jobs as jobs

    await _rate_limiter.require(
        key=f"{athlete_id}:account_export_download", limit=DOWNLOAD_LIMIT,
        window_seconds=DOWNLOAD_WINDOW_SECONDS, detail="Too many downloads. Try again in a while.",
    )
    user_id = await _owner_user_id(admin_db, athlete_id)
    job = await asyncio.to_thread(jobs.load_job, admin_db, str(job_id), user_id)
    if not job:
        raise HTTPException(status_code=404, detail="We couldn't find that download. Ask for your data again.")
    status = job.get("status")
    if jobs.is_expired(job):
        raise HTTPException(status_code=410, detail="This download has expired. Ask for your data again.")
    if status == "failed" or (status in jobs.ACTIVE_STATUSES and jobs.is_stale(job)):
        raise HTTPException(status_code=410, detail="This export didn't finish. Ask for your data again.")
    if status != "ready" or not job.get("storage_path"):
        raise HTTPException(status_code=409, detail="Your data isn't ready yet. We'll email you when it is.")
    try:
        url, filename = await asyncio.to_thread(jobs.signed_download_url, admin_db, job)
    except Exception:
        logger.exception("[account.export] signing failed job_id=%s", job_id)
        raise HTTPException(status_code=503, detail="Couldn't get your download. Try again in a minute.")
    return JSONResponse(
        content={
            "url": url,
            "expires_in": jobs.SIGNED_URL_SECONDS,
            "filename": filename,
            "expires_at": job.get("expires_at"),
        },
        headers={"Cache-Control": "no-store"},
    )
