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

Default pool size: asyncio picks min(32, cpu + 4), which is 5-6 threads on the 1-2 CPU
pods we run. Those threads mostly wait on supabase HTTP round trips rather than use CPU,
and a single request can gather 5-6 run_supabase_call reads at once, so one or two
dashboard loads filled the pool and queued every other request's DB calls toward their
10 s timeout. configure_default_executor() therefore sizes it from the CPU count with a
floor of DEFAULT_EXECUTOR_MIN_WORKERS (32): max(32, cpu + 4). Idle threads cost only their
stacks, and the HTTP connection pool (100 connections) stays the real limit on the
database. DEFAULT_EXECUTOR_WORKERS (env) overrides it with an exact size.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, TypeVar

from app.config import settings

logger = logging.getLogger(__name__)

T = TypeVar("T")

DEFAULT_EXECUTOR_MIN_WORKERS = 32

_llm_executor: ThreadPoolExecutor | None = None
_llm_lock = threading.Lock()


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


def default_executor_workers(cpu_count: int | None = None) -> int:
    """settings.DEFAULT_EXECUTOR_WORKERS when set above 0, else max(32, cpu + 4)."""
    configured = int(settings.DEFAULT_EXECUTOR_WORKERS or 0)
    if configured > 0:
        return configured
    cpus = cpu_count if cpu_count is not None else (os.cpu_count() or 1)
    return max(DEFAULT_EXECUTOR_MIN_WORKERS, cpus + 4)


def configure_default_executor(loop: asyncio.AbstractEventLoop | None = None) -> int:
    """Give the running loop a default executor of default_executor_workers() threads
    (see the module docstring). Returns the size."""
    workers = default_executor_workers()
    loop = loop or asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=workers, thread_name_prefix="asyncio"))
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
