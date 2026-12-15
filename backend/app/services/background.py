"""Fire-and-forget tasks that aren't garbage-collected mid-flight and don't fail silently."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Coroutine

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


def spawn(coro: Coroutine[Any, Any, Any], *, name: str | None = None, job: str | None = None) -> asyncio.Task:
    """Run ``coro`` in the background. Its log lines carry ``job`` (default: the task name,
    else the coroutine's name) plus whatever request context it was spawned from."""
    job = job or name or getattr(coro, "__qualname__", None)
    ctx = context_with(job=job)
    task = (
        asyncio.create_task(coro, context=ctx)
        if name is None
        else asyncio.create_task(coro, name=name, context=ctx)
    )
    if isinstance(task, asyncio.Task):  # tests patch create_task with a mock
        _tasks.add(task)
        task.add_done_callback(_done)
    return task
