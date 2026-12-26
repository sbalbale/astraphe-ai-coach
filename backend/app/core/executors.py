"""Thread pools for blocking work called from async code.

asyncio.to_thread() runs on the loop's default executor (min(32, cpu+4) threads). Short
supabase calls share it through run_supabase_call(), which gives each 10 s. Coach turns
and analysis generation hold a thread for 5-30 s, so a handful of them used to fill the
pool and push DB calls past that timeout ("Database request timed out" 503s).

Long work (model calls, whole-history biometrics passes) goes to its own bounded pool
instead (settings.LLM_EXECUTOR_WORKERS threads). Callers opt in:

    result = await run_llm_blocking(get_coach_response, athlete_id, message, ...)
    count = await run_long_blocking(save_every_day)   # same pool, for non-model work

configure_default_executor() / shutdown_executors() are called from main.py's startup and
shutdown hooks.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, TypeVar

from app.config import settings

logger = logging.getLogger(__name__)

T = TypeVar("T")

_llm_executor: ThreadPoolExecutor | None = None
_llm_lock = threading.Lock()
_default_executor: ThreadPoolExecutor | None = None


def llm_executor() -> ThreadPoolExecutor:
    """The pool for long model calls, created on first use (and again after
    shutdown_executors(), so an app restarted in the same process still works)."""
    global _llm_executor
    with _llm_lock:
        if _llm_executor is None:
            _llm_executor = ThreadPoolExecutor(
                max_workers=max(1, int(settings.LLM_EXECUTOR_WORKERS)),
                thread_name_prefix="llm",
            )
        return _llm_executor


async def run_llm_blocking(fn: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
    """Like asyncio.to_thread(), but on llm_executor(). Copies the context (request ids,
    trace span) into the worker thread, as to_thread does."""
    loop = asyncio.get_running_loop()
    ctx = contextvars.copy_context()
    call = functools.partial(ctx.run, fn, *args, **kwargs)
    return await loop.run_in_executor(llm_executor(), call)


# Same pool: multi-second DB passes (reprocess, backfill) must not hold default-pool threads
# that run_supabase_call's 10 s calls are waiting for.
run_long_blocking = run_llm_blocking


def configure_default_executor(loop: asyncio.AbstractEventLoop | None = None) -> int | None:
    """Replace the loop's default executor when settings.DEFAULT_EXECUTOR_WORKERS > 0.
    Returns the new size, or None when asyncio's default is kept."""
    global _default_executor
    workers = int(settings.DEFAULT_EXECUTOR_WORKERS or 0)
    if workers <= 0:
        return None
    loop = loop or asyncio.get_running_loop()
    _default_executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="asyncio")
    loop.set_default_executor(_default_executor)
    logger.info("[executors] default executor workers=%s", workers)
    return workers


def shutdown_executors() -> None:
    """Stop accepting new work. Doesn't block the shutdown hook; calls already queued or
    running (a reply's memory extraction, say) still finish, and the interpreter's exit
    waits for them as it does for any ThreadPoolExecutor."""
    global _llm_executor
    with _llm_lock:
        pool, _llm_executor = _llm_executor, None
    if pool is not None:
        pool.shutdown(wait=False)
