"""Prometheus metrics for the backend.

Everything lives on prometheus_client's default registry (so the default process_* and
python_* collectors are exported too) and is served by ``start_metrics_server()`` on its
own port (settings.METRICS_PORT, default 9464, 0 disables; unset means 0 when
APP_ENV=development). The FastAPI app never gets a /metrics route, so the endpoint is not
reachable through the API or its Service.

One uvicorn worker per pod, so no multiprocess mode. Prometheus scrapes with
honor_labels: true, so no metric may use the labels job, namespace, pod, app, instance or
node. Every label value is bounded: route templates (or "unmatched"), status codes, task
and loop names from code, configured model ids, fixed enums.

HTTP (RequestContextMiddleware, app/core/request_context.py)
  astraphe_http_requests_total{method, route, status}        Counter
  astraphe_http_request_duration_seconds{method, route}      Histogram
  astraphe_http_requests_in_progress                         Gauge

Background tasks (spawn(), app/services/background.py; task = the log "job" field)
  astraphe_background_task_runs_total{task, outcome}         Counter  outcome: success|error|cancelled
  astraphe_background_task_duration_seconds{task}            Histogram
  astraphe_background_tasks_in_progress{task}                Gauge

Long-running loops (token_refresh, garmin_poll, notification; each iteration is also its
own root trace "loop <name>", see app/core/tracing.py)
  astraphe_loop_iterations_total{loop, outcome}              Counter  outcome: success|error
  astraphe_loop_last_success_timestamp_seconds{loop}         Gauge (unix seconds)

LLM calls (generate_content / generate_content_stream, app/services/llm_provider.py)
  astraphe_llm_requests_total{provider, model, outcome}      Counter  provider: gemini|openai, outcome: success|error
  astraphe_llm_request_duration_seconds{provider, model}     Histogram
  astraphe_llm_tokens_total{provider, model, kind}           Counter  kind: prompt|completion

Cloudflare edge header (only while CLOUDFLARE_EDGE_SECRET is set, app/core/edge.py)
  astraphe_edge_header_total{result}                         Counter  result: valid|missing|invalid

Coach safety guard (app/services/safety_guard.py; counts only, never message text or ids)
  astraphe_coach_safety_events_total{kind}                   Counter  kind: self_harm|medical_emergency|minor_reminder

Event loop (start_loop_lag_monitor(), started from main.py when /metrics is served)
  astraphe_event_loop_lag_seconds                            Gauge    last sample
  astraphe_event_loop_lag_max_seconds                        Gauge    worst sample over the last 60 s (one 1 m scrape)
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import deque
from contextlib import contextmanager
from typing import Any, Iterable, Iterator

from prometheus_client import Counter, Gauge, Histogram, start_http_server

from app.core import tracing

logger = logging.getLogger(__name__)

DEFAULT_METRICS_PORT = 9464
UNMATCHED_ROUTE = "unmatched"

# --- HTTP ----------------------------------------------------------------------------------

HTTP_REQUESTS = Counter(
    "astraphe_http_requests_total",
    "HTTP requests handled, by route template and status code.",
    ["method", "route", "status"],
)
HTTP_REQUEST_DURATION = Histogram(
    "astraphe_http_request_duration_seconds",
    "HTTP request duration in seconds, by route template.",
    ["method", "route"],
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30),
)
HTTP_IN_PROGRESS = Gauge(
    "astraphe_http_requests_in_progress",
    "HTTP requests currently being handled.",
)

# --- Background tasks ----------------------------------------------------------------------

BACKGROUND_TASK_RUNS = Counter(
    "astraphe_background_task_runs_total",
    "Background tasks finished, by outcome (success, error, cancelled).",
    ["task", "outcome"],
)
BACKGROUND_TASK_DURATION = Histogram(
    "astraphe_background_task_duration_seconds",
    "Background task run time in seconds.",
    ["task"],
)
BACKGROUND_TASKS_IN_PROGRESS = Gauge(
    "astraphe_background_tasks_in_progress",
    "Background tasks currently running.",
    ["task"],
)

# --- Long-running loops --------------------------------------------------------------------

LOOP_ITERATIONS = Counter(
    "astraphe_loop_iterations_total",
    "Iterations of long-running background loops, by outcome (success, error).",
    ["loop", "outcome"],
)
LOOP_LAST_SUCCESS = Gauge(
    "astraphe_loop_last_success_timestamp_seconds",
    "Unix time of the loop's last successful iteration.",
    ["loop"],
)

# --- LLM -----------------------------------------------------------------------------------

LLM_REQUESTS = Counter(
    "astraphe_llm_requests_total",
    "LLM generate calls, by provider, model and outcome (success, error).",
    ["provider", "model", "outcome"],
)
LLM_REQUEST_DURATION = Histogram(
    "astraphe_llm_request_duration_seconds",
    "LLM generate call duration in seconds.",
    ["provider", "model"],
    buckets=(0.25, 0.5, 1, 2.5, 5, 10, 20, 30, 60, 120),
)
LLM_TOKENS = Counter(
    "astraphe_llm_tokens_total",
    "LLM tokens used, by kind (prompt, completion).",
    ["provider", "model", "kind"],
)

# --- Cloudflare edge header ------------------------------------------------------------------

EDGE_HEADER = Counter(
    "astraphe_edge_header_total",
    "Requests by Cloudflare edge header check (valid, missing, invalid); only counted while CLOUDFLARE_EDGE_SECRET is set.",
    ["result"],
)

# --- Event loop ----------------------------------------------------------------------------

EVENT_LOOP_LAG = Gauge(
    "astraphe_event_loop_lag_seconds",
    "How late the event loop woke from a 0.5 s sleep (blocking work on the loop), last sample.",
)
EVENT_LOOP_LAG_MAX = Gauge(
    "astraphe_event_loop_lag_max_seconds",
    "Worst event loop lag over the last 60 s (covers the 1 m scrape interval).",
)

LOOP_LAG_INTERVAL_SEC = 0.5
LOOP_LAG_WINDOW_SEC = 60.0


async def _sample_loop_lag(interval: float = LOOP_LAG_INTERVAL_SEC) -> None:
    window: deque[float] = deque(maxlen=max(1, int(LOOP_LAG_WINDOW_SEC / interval)))
    while True:
        start = time.perf_counter()
        await asyncio.sleep(interval)
        lag = max(0.0, time.perf_counter() - start - interval)
        EVENT_LOOP_LAG.set(lag)
        window.append(lag)
        EVENT_LOOP_LAG_MAX.set(max(window))


_loop_lag_task: asyncio.Task | None = None


def start_loop_lag_monitor(interval: float = LOOP_LAG_INTERVAL_SEC) -> asyncio.Task:
    """Start sampling event loop lag on the running loop. Idempotent per loop: a task
    left over from another (possibly closed) loop is replaced, not reused."""
    global _loop_lag_task
    loop = asyncio.get_running_loop()
    if _loop_lag_task is None or _loop_lag_task.done() or _loop_lag_task.get_loop() is not loop:
        _loop_lag_task = loop.create_task(
            _sample_loop_lag(interval), name="metrics.loop_lag"
        )
    return _loop_lag_task


async def stop_loop_lag_monitor() -> None:
    global _loop_lag_task
    task, _loop_lag_task = _loop_lag_task, None
    if task is None or task.done():
        return
    task_loop = task.get_loop()
    if task_loop.is_closed() or task_loop is not asyncio.get_running_loop():
        # Left over from a loop that ended without stopping it: can't await it here.
        if not task_loop.is_closed():
            task_loop.call_soon_threadsafe(task.cancel)
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:  # expected: we just cancelled it
        pass


# --- Coach safety guard ---------------------------------------------------------------------

COACH_SAFETY_EVENTS = Counter(
    "astraphe_coach_safety_events_total",
    "Coach safety guard events by kind (self_harm, medical_emergency, minor_reminder); no content or ids.",
    ["kind"],
)

# --- Series initialisation ---------------------------------------------------------------

# The long-running loops started from main.py (each calls loop_iteration with one of these).
KNOWN_LOOPS = ("token_refresh", "garmin_poll", "notification", "retention", "account_cleanup")


def init_known_series(llm_models: Iterable[tuple[str, str | None]] = ()) -> None:
    """Create the label sets we know about up front, at 0.

    prometheus_client only creates a labelled series on first use, so a counter's first
    increments happen before Prometheus has ever seen it: the series first appears at N, not
    0, and rate()/increase() read 0 until it moves again. For rare events (an LLM call, a
    loop error) that hides most of the data. ``llm_models`` is (provider, model) pairs, from
    llm_provider.known_llm_models().
    """
    for loop in KNOWN_LOOPS:
        for outcome in ("success", "error"):
            LOOP_ITERATIONS.labels(loop=loop, outcome=outcome)
    for result in ("valid", "missing", "invalid"):
        EDGE_HEADER.labels(result=result)
    for kind in ("self_harm", "medical_emergency", "minor_reminder"):
        COACH_SAFETY_EVENTS.labels(kind=kind)
    for provider, model in llm_models:
        if not model:
            continue
        for outcome in ("success", "error"):
            LLM_REQUESTS.labels(provider=provider, model=model, outcome=outcome)
        LLM_REQUEST_DURATION.labels(provider=provider, model=model)
        for kind in ("prompt", "completion"):
            LLM_TOKENS.labels(provider=provider, model=model, kind=kind)


# --- Recording helpers ---------------------------------------------------------------------

_HTTP_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})


def record_http_request(method: str, route: str, status: int, duration_sec: float) -> None:
    # Clients can send any method token; anything unusual collapses to "OTHER".
    method = method if method in _HTTP_METHODS else "OTHER"
    HTTP_REQUESTS.labels(method=method, route=route, status=str(status)).inc()
    HTTP_REQUEST_DURATION.labels(method=method, route=route).observe(duration_sec)


@contextmanager
def loop_iteration(loop: str) -> Iterator[None]:
    """Wrap one iteration of a long-running loop: counts success or error (an exception is
    re-raised for the loop's own handler) and stamps the last success time. Cancellation
    (BaseException) is not counted. Each iteration is its own trace (root span "loop <loop>")."""
    try:
        with tracing.loop_span(loop):
            yield
    except Exception:
        LOOP_ITERATIONS.labels(loop=loop, outcome="error").inc()
        raise
    LOOP_ITERATIONS.labels(loop=loop, outcome="success").inc()
    LOOP_LAST_SUCCESS.labels(loop=loop).set(time.time())


def record_llm_call(
    provider: str,
    model: str | None,
    duration_sec: float,
    *,
    ok: bool,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
) -> None:
    model = model or "unknown"
    LLM_REQUESTS.labels(provider=provider, model=model, outcome="success" if ok else "error").inc()
    LLM_REQUEST_DURATION.labels(provider=provider, model=model).observe(duration_sec)
    for kind, n in (("prompt", prompt_tokens), ("completion", completion_tokens)):
        if isinstance(n, int) and not isinstance(n, bool) and n > 0:
            LLM_TOKENS.labels(provider=provider, model=model, kind=kind).inc(n)


def llm_token_counts(resp: Any) -> tuple[int | None, int | None]:
    """(prompt, completion) tokens from a response: the OpenAI shim's ``usage`` dict or
    Gemini's ``usage_metadata`` (completion includes thinking tokens, which are billed as
    output)."""
    if resp is None:
        return None, None
    usage = getattr(resp, "usage", None)
    if isinstance(usage, dict):
        return usage.get("prompt_tokens"), usage.get("output_tokens")
    meta = getattr(resp, "usage_metadata", None)
    if meta is None:
        return None, None

    def _int(name: str) -> int | None:
        v = getattr(meta, name, None)
        return v if isinstance(v, int) and not isinstance(v, bool) else None

    candidates, thoughts = _int("candidates_token_count"), _int("thoughts_token_count")
    completion = None if candidates is None and thoughts is None else (candidates or 0) + (thoughts or 0)
    return _int("prompt_token_count"), completion


# --- /metrics server -----------------------------------------------------------------------

_server_lock = threading.Lock()
_server_started = False


def metrics_port() -> int:
    from app.config import settings

    if settings.METRICS_PORT is not None:
        return int(settings.METRICS_PORT)
    return 0 if settings.APP_ENV == "development" else DEFAULT_METRICS_PORT


def start_metrics_server(port: int | None = None) -> bool:
    """Serve the default registry on ``port`` (default: metrics_port()) in a daemon thread.
    Idempotent; a taken port logs a warning instead of failing startup. Returns True when the
    server is running."""
    global _server_started
    port = metrics_port() if port is None else int(port)
    if port <= 0:
        return False
    with _server_lock:
        if _server_started:
            return True
        try:
            start_http_server(port)
        except OSError as exc:
            logger.warning("[metrics] could not serve /metrics on port %s: %s", port, exc)
            return False
        _server_started = True
    logger.info("[metrics] serving /metrics on port %s", port)
    return True
