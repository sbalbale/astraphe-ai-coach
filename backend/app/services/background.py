"""Fire-and-forget tasks that aren't garbage-collected mid-flight and don't fail silently."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Coroutine

from app.core import metrics, tracing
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


async def _measured(coro: Awaitable[Any], task: str, traced: bool = True) -> Any:
    """Await ``coro``, recording its run time and outcome under ``task`` (and, if ``traced``,
    inside a "task <task>" span: a child of the spawning request's span, since the task runs
    in a copy of the spawner's context)."""
    metrics.BACKGROUND_TASKS_IN_PROGRESS.labels(task=task).inc()
    start = time.perf_counter()
    outcome = "error"
    try:
        if traced:
            with tracing.task_span(task):
                result = await coro
        else:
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


def spawn(
    coro: Coroutine[Any, Any, Any],
    *,
    name: str | None = None,
    job: str | None = None,
    traced: bool = True,
) -> asyncio.Task:
    """Run ``coro`` in the background. Its log lines carry ``job`` (default: the task name,
    else the coroutine's name) plus whatever request context it was spawned from; the same
    value labels its metrics (``task``). ``traced=False`` skips the "task" span: for
    never-ending loops, whose span would never end (each iteration traces itself)."""
    job = job or name or getattr(coro, "__qualname__", None) or "unknown"
    ctx = context_with(job=job)
    wrapped = _measured(coro, job, traced)
    task = (
        asyncio.create_task(wrapped, context=ctx)
        if name is None
        else asyncio.create_task(wrapped, name=name, context=ctx)
    )
    if isinstance(task, asyncio.Task):  # tests patch create_task with a mock
        _tasks.add(task)
        task.add_done_callback(_done)
    return task
