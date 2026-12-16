"""Fire-and-forget tasks that aren't garbage-collected mid-flight and don't fail silently."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Coroutine

from app.core import metrics
from app.core.log_config import context_with

logger = logging.getLogger(__name__)

# The event loop only keeps weak references to tasks; without a strong reference a
# running task can be collected before it finishes.
_tasks: set[asyncio.Task] = set()


def _done(task: asyncio.Task) -> None:
    _tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error("background task %s failed", task.get_name(), exc_info=exc)


async def _measured(coro: Awaitable[Any], task: str) -> Any:
    """Await ``coro``, recording its run time and outcome under ``task``."""
    metrics.BACKGROUND_TASKS_IN_PROGRESS.labels(task=task).inc()
    start = time.perf_counter()
    outcome = "error"
    try:
        result = await coro
        outcome = "success"
        return result
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    finally:
        metrics.BACKGROUND_TASKS_IN_PROGRESS.labels(task=task).dec()
        metrics.BACKGROUND_TASK_DURATION.labels(task=task).observe(time.perf_counter() - start)
        metrics.BACKGROUND_TASK_RUNS.labels(task=task, outcome=outcome).inc()


def spawn(coro: Coroutine[Any, Any, Any], *, name: str | None = None, job: str | None = None) -> asyncio.Task:
    """Run ``coro`` in the background. Its log lines carry ``job`` (default: the task name,
    else the coroutine's name) plus whatever request context it was spawned from; the same
    value labels its metrics (``task``)."""
    job = job or name or getattr(coro, "__qualname__", None) or "unknown"
    ctx = context_with(job=job)
    wrapped = _measured(coro, job)
    task = (
        asyncio.create_task(wrapped, context=ctx)
        if name is None
        else asyncio.create_task(wrapped, name=name, context=ctx)
    )
    if isinstance(task, asyncio.Task):  # tests patch create_task with a mock
        _tasks.add(task)
        task.add_done_callback(_done)
    return task
