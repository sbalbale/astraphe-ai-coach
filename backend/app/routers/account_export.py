"""GET /v1/account/export: "Download my data" (access and portability rights)."""

from __future__ import annotations

import asyncio
import logging
import queue
import threading
from datetime import datetime, timezone
from typing import Any, AsyncIterator

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse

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


@router.get("/export")
async def export_account_data(
    athlete_id: str = Depends(get_current_athlete),
    auth_user = Depends(get_recently_authenticated_user),
    db = Depends(get_user_db),
    admin_db = Depends(get_admin_db),
):
    """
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
