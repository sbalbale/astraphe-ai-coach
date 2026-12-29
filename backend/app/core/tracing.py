"""OpenTelemetry tracing for the backend (traces go to Tempo over OTLP/HTTP).

Off unless ``OTEL_EXPORTER_OTLP_ENDPOINT`` (or ``OTEL_EXPORTER_OTLP_TRACES_ENDPOINT``) is
set and ``OTEL_SDK_DISABLED`` isn't "true": local dev and tests get no exporter, no
network and no instrumentation. Everything else follows the standard OTEL_* variables
(sampler via OTEL_TRACES_SAMPLER / OTEL_TRACES_SAMPLER_ARG, default parentbased_always_on;
batch tuning via OTEL_BSP_*; OTEL_SERVICE_NAME / OTEL_RESOURCE_ATTRIBUTES).

What gets traced
  server span per request     FastAPIInstrumentor (outermost, wraps RequestContextMiddleware;
                              /health excluded). Attributes added here: app.request_id,
                              enduser.id (the athlete_id, once auth resolves it).
  "loop <name>"               one root span per long-running loop iteration (metrics.loop_iteration)
  "task <name>"               background.spawn(), child of the spawning request's span
  "llm <model>"               generate_content / generate_content_stream (llm_provider._MeteredModels):
                              gen_ai.* attributes and token counts, never prompts or completions
  httpx / redis client spans  HTTPXClientInstrumentor, RedisInstrumentor (redis statements are
                              sanitized to "CMD ? ?" by the instrumentation itself)

Privacy: no request/response headers or bodies are captured. Every span's URL attributes
(url.full, http.url, http.target, url.query) go through ``redact_url`` when the span
starts: values of sensitive query parameters (OAuth codes, tokens, client secrets, API
keys, signatures; see log_config.is_sensitive_key) become "REDACTED", as do URL
credentials.

Log lines carry trace_id / span_id whenever a span is active (log_config.ContextFilter).
"""

from __future__ import annotations

import contextvars
import logging
import os
import re
import traceback
from contextlib import contextmanager
from typing import Any, Iterator
from urllib.parse import unquote_plus, urlsplit, urlunsplit

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.trace import Span, SpanKind, Status, StatusCode

from app.core.log_config import is_sensitive_key, redact_secret_path, redact_text

logger = logging.getLogger(__name__)

DEFAULT_SERVICE_NAME = "astraphe-api"
TRACER_NAME = "astraphe"
REDACTED = "REDACTED"
# Regexes (comma-separated, matched with re.search against the full URL).
EXCLUDED_URLS = r"/health(\?|$)"

# URL-valued attributes (old and new HTTP semconv) and the query-only one.
# url.path too: the Strava webhook carries a secret path segment (redact_secret_path).
_URL_ATTRS = ("url.full", "http.url", "http.target", "url.path")
_QUERY_ATTRS = ("url.query",)

# The request's server span, so auth (log_config.bind) can tag it with enduser.id even when
# a child span (an httpx call made by the dependency) happens to be current.
_request_span: contextvars.ContextVar[Span | None] = contextvars.ContextVar("astraphe_request_span", default=None)

_provider: Any = None  # the SDK TracerProvider once configured, else None
_owns_provider = False  # True when we built it (and so may shut it down)
_instrumented_apps: list[Any] = []
_global_instrumentors: list[Any] = []


# --- Enablement / setup ----------------------------------------------------------------------


def tracing_enabled_by_env() -> bool:
    if (os.environ.get("OTEL_SDK_DISABLED") or "").strip().lower() == "true":
        return False
    return bool(
        (os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or "").strip()
        or (os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT") or "").strip()
    )


def is_enabled() -> bool:
    return _provider is not None


def build_resource() -> Any:
    from opentelemetry.sdk.resources import SERVICE_NAME, Resource

    from app.config import settings

    attrs: dict[str, Any] = {
        "service.version": settings.APP_VERSION,
        "deployment.environment": settings.APP_ENV,
        "deployment.environment.name": settings.APP_ENV,
    }
    pod = (os.environ.get("HOSTNAME") or "").strip()
    if pod:
        attrs["k8s.pod.name"] = pod
    # OTEL_SERVICE_NAME / OTEL_RESOURCE_ATTRIBUTES are read by Resource.create; only fall
    # back to our name when neither set one.
    resource = Resource.create(attrs)
    if str(resource.attributes.get(SERVICE_NAME, "")).startswith("unknown_service"):
        resource = resource.merge(Resource({SERVICE_NAME: DEFAULT_SERVICE_NAME}))
    return resource


def _build_provider() -> Any:
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    # No sampler argument: the SDK reads OTEL_TRACES_SAMPLER(_ARG), default parentbased_always_on.
    provider = TracerProvider(resource=build_resource())
    # No endpoint argument: the exporter reads OTEL_EXPORTER_OTLP_(TRACES_)ENDPOINT and
    # appends /v1/traces to the base endpoint.
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    return provider


def configure_tracing(app: Any, provider: Any = None) -> bool:
    """Set up tracing and instrument ``app``. Returns True when tracing is on.

    ``provider`` (tests) is used as-is and not installed as the global provider (OpenTelemetry
    allows setting that only once per process); without it, tracing turns on only when the
    OTLP endpoint env var is set. Idempotent: a second call reuses the configured provider
    and never instruments the same app twice.
    """
    global _provider, _owns_provider
    if _provider is None:
        if provider is None:
            if not tracing_enabled_by_env():
                return False
            try:
                provider = _build_provider()
            except Exception:  # expected: a broken exporter config must not stop the API
                logger.warning("[tracing] could not set up tracing; continuing without it", exc_info=True)
                return False
            trace.set_tracer_provider(provider)
            _owns_provider = True
        else:
            _owns_provider = False
        provider.add_span_processor(_build_redacting_processor())
        _provider = provider
        _instrument_clients(provider)
        logger.info("[tracing] enabled")

    if app is not None and app not in _instrumented_apps:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

        FastAPIInstrumentor.instrument_app(
            app,
            tracer_provider=_provider,
            excluded_urls=EXCLUDED_URLS,
            server_request_hook=_server_request_hook,
            # The per-message "http send" / "http receive" spans are noise here.
            exclude_spans=["receive", "send"],
        )
        _instrumented_apps.append(app)
        add_handler = getattr(app, "add_event_handler", None)
        if add_handler is not None:
            add_handler("shutdown", shutdown_tracing)
    return True


def _instrument_clients(provider: Any) -> None:
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.instrumentation.redis import RedisInstrumentor

    hooks: dict[type, dict[str, Any]] = {
        HTTPXClientInstrumentor: {
            "request_hook": _client_request_hook,
            "async_request_hook": _async_client_request_hook,
        },
    }
    for instrumentor in (HTTPXClientInstrumentor(), RedisInstrumentor()):
        if instrumentor.is_instrumented_by_opentelemetry:
            continue
        try:
            instrumentor.instrument(tracer_provider=provider, **hooks.get(type(instrumentor), {}))
            _global_instrumentors.append(instrumentor)
        except Exception:  # expected: one library's instrumentation failing must not stop the rest
            logger.warning("[tracing] %s failed", type(instrumentor).__name__, exc_info=True)


def shutdown_tracing() -> None:
    """Flush pending spans (app shutdown). Shuts the provider down only if we created it."""
    if _provider is None:
        return
    try:
        _provider.force_flush()
        if _owns_provider:
            _provider.shutdown()
    except Exception:  # expected: never fail shutdown over telemetry
        logger.debug("[tracing] flush on shutdown failed", exc_info=True)


def reset_for_tests() -> None:
    """Undo configure_tracing (uninstrument everything, forget the provider). Tests only."""
    global _provider, _owns_provider
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    for app in _instrumented_apps:
        try:
            FastAPIInstrumentor.uninstrument_app(app)
        except Exception:  # expected: best-effort teardown
            pass
    _instrumented_apps.clear()
    for instrumentor in _global_instrumentors:
        try:
            instrumentor.uninstrument()
        except Exception:  # expected: best-effort teardown
            pass
    _global_instrumentors.clear()
    _provider = None
    _owns_provider = False


def get_tracer() -> trace.Tracer:
    """Our tracer: the configured provider's, else the global (no-op until one is set)."""
    if _provider is not None:
        return _provider.get_tracer(TRACER_NAME)
    return trace.get_tracer(TRACER_NAME)


# --- Redaction -------------------------------------------------------------------------------


def redact_query(query: str) -> str:
    """Replace the values of sensitive parameters in a raw query string."""
    if not query:
        return query
    out = []
    for piece in query.split("&"):
        name, sep, _value = piece.partition("=")
        if sep and is_sensitive_key(unquote_plus(name).strip()):
            piece = f"{name}={REDACTED}"
        out.append(piece)
    return "&".join(out)


def redact_url(url: str) -> str:
    """``url`` with sensitive query/fragment parameter values, any user:password and any
    secret path segment removed. Works on full URLs and on bare targets ("/path?code=...")."""
    if not url or not isinstance(url, str):
        return url
    url = redact_secret_path(url)
    try:
        parts = urlsplit(url)
    except ValueError:  # expected: unparseable URL; keep only what can't carry a secret
        return url.split("?", 1)[0].split("#", 1)[0]
    netloc = parts.netloc
    if "@" in netloc:
        netloc = f"{REDACTED}:{REDACTED}@{netloc.rsplit('@', 1)[1]}"
    query = redact_query(parts.query)
    fragment = redact_query(parts.fragment) if "=" in parts.fragment else parts.fragment
    if (netloc, query, fragment) == (parts.netloc, parts.query, parts.fragment):
        return url
    return urlunsplit((parts.scheme, netloc, parts.path, query, fragment))


def redact_span_attributes(span: Any) -> None:
    attrs = getattr(span, "attributes", None) or {}
    for key in _URL_ATTRS:
        value = attrs.get(key)
        if isinstance(value, str):
            clean = redact_url(value)
            if clean != value:
                span.set_attribute(key, clean)
    for key in _QUERY_ATTRS:
        value = attrs.get(key)
        if isinstance(value, str):
            clean = redact_query(value)
            if clean != value:
                span.set_attribute(key, clean)


def _redact_quietly(span: Any) -> None:
    try:
        redact_span_attributes(span)
    except Exception:  # expected: never break a span over redaction bookkeeping
        logger.debug("[tracing] span redaction failed", exc_info=True)


def _build_redacting_processor() -> Any:
    from opentelemetry.sdk.trace import SpanProcessor

    class RedactingSpanProcessor(SpanProcessor):
        """Scrubs URL attributes on every span before any exporter sees it: when the span
        starts (httpx passes the URL as a start attribute) and again as it ends, while it is
        still writable (``_on_ending``, the SDK's pre-end hook; the ASGI server span sets its
        URL attributes after starting)."""

        def on_start(self, span: Any, parent_context: Any = None) -> None:
            _redact_quietly(span)

        def _on_ending(self, span: Any) -> None:
            _redact_quietly(span)

    return RedactingSpanProcessor()


# Instrumentation hooks: the same scrub at the point each library sets the URL, so redaction
# doesn't rest on the SDK's private _on_ending alone.
def _server_request_hook(span: Any, scope: Any) -> None:
    if span is not None and span.is_recording():
        _redact_quietly(span)


def _client_request_hook(span: Any, request: Any) -> None:
    if span is not None and span.is_recording():
        _redact_quietly(span)


async def _async_client_request_hook(span: Any, request: Any) -> None:
    _client_request_hook(span, request)


# --- Span helpers used across the app --------------------------------------------------------


def start_request(request_id: str) -> contextvars.Token | None:
    """Called by RequestContextMiddleware inside the server span: tags it with the request id
    and remembers it for set_enduser()."""
    span = trace.get_current_span()
    if not span.is_recording():
        return None
    span.set_attribute("app.request_id", request_id)
    return _request_span.set(span)


def end_request(token: contextvars.Token | None) -> None:
    if token is not None:
        _request_span.reset(token)


def set_enduser(athlete_id: Any) -> None:
    """Tag the request's server span with enduser.id (the athlete_id, a pseudonymous UUID)."""
    if athlete_id is None:
        return
    span = _request_span.get()
    if span is not None and span.is_recording():
        span.set_attribute("enduser.id", str(athlete_id))


_URL_IN_TEXT = re.compile(r"https?://[^\s'\"<>]+")
_PAIR_IN_TEXT = re.compile(r"([A-Za-z][\w.-]*)=([^\s&'\",;)}\]]+)")


def safe_text(text: str) -> str:
    """Text for a span (exception messages, stack traces): the log redaction, URL query
    redaction (httpx errors quote the full request URL), and any other name=value pair with a
    sensitive name."""
    text = _URL_IN_TEXT.sub(lambda m: redact_url(m.group(0)), redact_text(text))
    return _PAIR_IN_TEXT.sub(
        lambda m: f"{m.group(1)}={REDACTED}" if is_sensitive_key(m.group(1)) and m.group(2) != REDACTED else m.group(0),
        text,
    )


def record_error(span: Span, exc: BaseException) -> None:
    """Mark ``span`` failed and add the exception event, with message and stack redacted."""
    if not span.is_recording():
        return
    span.record_exception(
        exc,
        attributes={
            "exception.message": safe_text(str(exc)),
            "exception.stacktrace": safe_text("".join(traceback.format_exception(exc))),
        },
    )
    span.set_attribute("error.type", type(exc).__name__)
    span.set_status(Status(StatusCode.ERROR, type(exc).__name__))


def record_exception(exc: BaseException) -> None:
    """record_error on the current span."""
    record_error(trace.get_current_span(), exc)


@contextmanager
def _span(name: str, attrs: dict[str, Any], context: Context | None = None) -> Iterator[Span]:
    with get_tracer().start_as_current_span(
        name, context=context, kind=SpanKind.INTERNAL, record_exception=False, set_status_on_exception=False
    ) as span:
        if span.is_recording():
            span.set_attributes(attrs)
        try:
            yield span
        except Exception as exc:  # recorded, then re-raised for the caller's own handling
            record_error(span, exc)
            raise


@contextmanager
def loop_span(loop: str) -> Iterator[None]:
    """One iteration of a long-running loop as its own trace: a new root span (empty parent
    context), never a child of whatever was current."""
    with _span(f"loop {loop}", {"app.loop": loop}, context=Context()):
        yield


@contextmanager
def task_span(task: str) -> Iterator[None]:
    """A background task as a child of the current (spawning) context."""
    with _span(f"task {task}", {"app.task": task}):
        yield


_GEN_AI_SYSTEMS = {"gemini": "gcp.gemini", "openai": "openai"}


def start_llm_span(provider: str, model: str | None, *, stream: bool = False) -> Span:
    """A CLIENT span for one LLM call (not made current; see use_llm_span). Only metadata:
    never prompts, system instructions, tool arguments or completions."""
    model = model or "unknown"
    span = get_tracer().start_span(f"llm {model}", kind=SpanKind.CLIENT)
    if span.is_recording():
        span.set_attribute("gen_ai.system", _GEN_AI_SYSTEMS.get(provider, provider))
        span.set_attribute("gen_ai.operation.name", "generate_content")
        span.set_attribute("gen_ai.request.model", model)
        span.set_attribute("app.llm.stream", stream)
    return span


def use_llm_span(span: Span) -> Any:
    """Make ``span`` current for a block (so the SDK's HTTP calls nest under it) without
    ending it or recording exceptions (the caller does that)."""
    return trace.use_span(span, end_on_exit=False, record_exception=False, set_status_on_exception=False)


def finish_llm_span(
    span: Span,
    *,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    error: BaseException | None = None,
) -> None:
    try:
        if span.is_recording():
            for key, n in (("gen_ai.usage.input_tokens", input_tokens), ("gen_ai.usage.output_tokens", output_tokens)):
                if isinstance(n, int) and not isinstance(n, bool) and n >= 0:
                    span.set_attribute(key, n)
            if error is not None:
                # Type only, no exception event: an SDK error message can echo request content.
                span.set_attribute("error.type", type(error).__name__)
                span.set_status(Status(StatusCode.ERROR, type(error).__name__))
    finally:
        span.end()
