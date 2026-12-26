from __future__ import annotations

import asyncio
from typing import Any, Awaitable


async def gather_or_cancel(*aws: Awaitable[Any]) -> list[Any]:
    """
    asyncio.gather that, when one awaitable raises, cancels the others before re-raising
    that first exception unchanged (no ExceptionGroup, so FastAPI still sees the original
    HTTPException).

    Plain gather leaves the siblings running: their transient-retry sleeps and remaining
    work carry on after the request has already failed, and a sibling that fails later
    logs "Task exception was never retrieved". A blocking call already running in a
    worker thread can't be interrupted, but it is not retried or followed by more awaits.
    """
    tasks = [asyncio.ensure_future(a) for a in aws]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for t in tasks:
            if not t.done():
                t.cancel()
        # Wait for the cancellations and consume every sibling's outcome.
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
