"""OpenTelemetry tracing (app/core/tracing.py): spans, log correlation, redaction, no-op mode.

Every test injects its own TracerProvider with an in-memory exporter (OpenTelemetry lets the
global provider be set only once per process, so tracing.configure_tracing never sets it
when a provider is passed) and undoes all instrumentation afterwards.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpcore
import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode

from app.core import metrics, tracing
from app.core.log_config import ContextFilter, JsonFormatter, TextFormatter, bind, trace_ids
from app.core.request_context import RequestContextMiddleware
from app.services import background, llm_provider


@pytest.fixture
def exporter():
    tracing.reset_for_tests()
    provider = TracerProvider()
    mem = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(mem))
    tracing.configure_tracing(None, provider=provider)
    yield mem
    tracing.reset_for_tests()
    provider.shutdown()


def _spans(mem, name=None):
    spans = list(mem.get_finished_spans())
    return [s for s in spans if s.name == name] if name else spans


def _capture_logger(fmt: logging.Formatter | None = None):
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(fmt or JsonFormatter())
    handler.addFilter(ContextFilter())
    lg = logging.getLogger("tests.tracing.capture")
    lg.handlers = [handler]
    lg.propagate = False
    lg.setLevel(logging.INFO)
    return lg, stream


def _lines(stream):
    return [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]


def _hex(span_id: int, width: int) -> str:
    return format(span_id, f"0{width}x")


# --- Server span ------------------------------------------------------------------------------


def _test_app():
    app = FastAPI()
    lg, stream = _capture_logger()
    seen = {}

    @app.get("/health")
    async def health():
        return {"ok": True}

    @app.get("/api/v1/thing/{thing_id}")
    async def thing(thing_id: str):
        bind(athlete_id="athlete-uuid-1")  # what auth does (dependencies.py)
        seen["ids"] = trace_ids()
        lg.info("inside the route")
        return {"id": thing_id}

    @app.get("/boom")
    async def boom():
        raise RuntimeError("kaboom https://x.example/cb?code=SECRETCODE")

    app.add_middleware(RequestContextMiddleware)
    return app, stream, seen


def test_server_span_wraps_request_context_and_carries_request_and_user(exporter):
    app, stream, seen = _test_app()
    tracing.configure_tracing(app)
    with TestClient(app) as client:
        resp = client.get("/api/v1/thing/42?code=OAUTHCODE&page=2", headers={"X-Request-ID": "req-abcdef12"})
    assert resp.status_code == 200

    (server,) = _spans(exporter, "GET /api/v1/thing/{thing_id}")
    assert server.kind == SpanKind.SERVER
    assert server.attributes["app.request_id"] == "req-abcdef12"
    assert server.attributes["enduser.id"] == "athlete-uuid-1"
    # The route ran inside the server span, and its log line carries that trace.
    trace_id = _hex(server.context.trace_id, 32)
    assert seen["ids"] == (trace_id, _hex(server.context.span_id, 16))
    (line,) = [l for l in _lines(stream) if l["msg"] == "inside the route"]
    assert line["trace_id"] == trace_id and len(line["trace_id"]) == 32
    assert line["span_id"] == _hex(server.context.span_id, 16) and len(line["span_id"]) == 16
    assert line["request_id"] == "req-abcdef12"
    # The OAuth code in the query string never reaches the span.
    flat = json.dumps({k: str(v) for k, v in server.attributes.items()})
    assert "OAUTHCODE" not in flat
    assert "page=2" in flat
    # No send/receive sub-spans, no header capture.
    assert not [s for s in _spans(exporter) if s.name.endswith((" http send", " http receive"))]
    assert not [k for k in server.attributes if "header" in k]


def test_health_is_not_traced(exporter):
    app, _, _ = _test_app()
    tracing.configure_tracing(app)
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
    assert _spans(exporter) == []


def test_unhandled_error_marks_the_server_span_with_a_redacted_exception(exporter):
    app, _, _ = _test_app()
    tracing.configure_tracing(app)
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/boom").status_code == 500
    (server,) = _spans(exporter, "GET /boom")
    assert server.status.status_code == StatusCode.ERROR
    (event,) = [e for e in server.events if e.name == "exception"]
    assert event.attributes["exception.type"] == "RuntimeError"
    assert "SECRETCODE" not in event.attributes["exception.message"]
    assert "SECRETCODE" not in event.attributes["exception.stacktrace"]
    assert "code=REDACTED" in event.attributes["exception.message"]


def test_configure_is_idempotent_per_app(exporter):
    app, _, _ = _test_app()
    assert tracing.configure_tracing(app) is True
    assert tracing.configure_tracing(app) is True
    with TestClient(app) as client:
        client.get("/api/v1/thing/1")
    assert len(_spans(exporter, "GET /api/v1/thing/{thing_id}")) == 1


# --- Log correlation --------------------------------------------------------------------------


def test_log_lines_carry_ids_of_the_active_span(exporter):
    lg, stream = _capture_logger()
    with tracing.get_tracer().start_as_current_span("work") as span:
        lg.info("in span")
    lg.info("after span")
    inside, after = _lines(stream)
    assert inside["trace_id"] == _hex(span.get_span_context().trace_id, 32)
    assert inside["span_id"] == _hex(span.get_span_context().span_id, 16)
    assert "trace_id" not in after and "span_id" not in after


def test_text_format_shows_trace_id_too(exporter):
    lg, stream = _capture_logger(TextFormatter())
    with tracing.get_tracer().start_as_current_span("work") as span:
        lg.info("hello")
    assert f"trace_id={_hex(span.get_span_context().trace_id, 32)}" in stream.getvalue()


def test_no_trace_fields_when_tracing_is_off():
    tracing.reset_for_tests()
    lg, stream = _capture_logger()
    # The global provider is the API's no-op one: spans are invalid, so nothing is added.
    with trace.get_tracer("t").start_as_current_span("noop"):
        lg.info("no tracing")
    (line,) = _lines(stream)
    assert "trace_id" not in line and "span_id" not in line
    assert trace_ids() is None


# --- Loops, background tasks ------------------------------------------------------------------


def test_loop_iteration_is_its_own_root_trace(exporter):
    tracer = tracing.get_tracer()
    with tracer.start_as_current_span("outer"):
        with metrics.loop_iteration("__t__"):
            pass
        with pytest.raises(ValueError):
            with metrics.loop_iteration("__t__"):
                raise ValueError("token=abc123secret")
    ok, failed = _spans(exporter, "loop __t__")
    (outer,) = _spans(exporter, "outer")
    for span in (ok, failed):
        assert span.parent is None
        assert span.context.trace_id != outer.context.trace_id
        assert span.attributes["app.loop"] == "__t__"
    assert ok.context.trace_id != failed.context.trace_id
    assert ok.status.status_code != StatusCode.ERROR
    assert failed.status.status_code == StatusCode.ERROR
    (event,) = failed.events
    assert "abc123secret" not in event.attributes["exception.message"]


def test_spawned_task_is_a_child_of_the_spawning_span(exporter):
    async def job():
        tracing.get_tracer().start_span("inner").end()

    async def main():
        with tracing.get_tracer().start_as_current_span("request") as parent:
            task = background.spawn(job(), job="__t__.job")
        await task
        return parent

    parent = asyncio.run(main())
    (task_span,) = _spans(exporter, "task __t__.job")
    (inner,) = _spans(exporter, "inner")
    assert task_span.parent.span_id == parent.get_span_context().span_id
    assert task_span.context.trace_id == parent.get_span_context().trace_id
    assert task_span.attributes["app.task"] == "__t__.job"
    assert inner.parent.span_id == task_span.context.span_id


def test_spawn_untraced_makes_no_task_span(exporter):
    async def job():
        return None

    async def main():
        await background.spawn(job(), job="__t__.loop", traced=False)

    asyncio.run(main())
    assert _spans(exporter, "task __t__.loop") == []


def test_failed_task_span_has_error_status(exporter):
    async def bad():
        raise RuntimeError("nope")

    async def main():
        await asyncio.gather(background.spawn(bad(), job="__t__.bad"), return_exceptions=True)

    asyncio.run(main())
    (span,) = _spans(exporter, "task __t__.bad")
    assert span.status.status_code == StatusCode.ERROR


# --- LLM --------------------------------------------------------------------------------------

PROMPT = "PROMPT-TEXT my resting HR is 48"
COMPLETION = "COMPLETION-TEXT go easy today"


def _no_content(span):
    blob = json.dumps({k: str(v) for k, v in span.attributes.items()})
    blob += json.dumps([{k: str(v) for k, v in e.attributes.items()} for e in span.events])
    assert "PROMPT-TEXT" not in blob and "COMPLETION-TEXT" not in blob


def test_llm_span_has_gen_ai_metadata_and_no_content(exporter):
    usage = SimpleNamespace(prompt_token_count=100, candidates_token_count=20, thoughts_token_count=5)
    inner = MagicMock()
    inner.generate_content.return_value = SimpleNamespace(usage_metadata=usage, text=COMPLETION)
    models = llm_provider._MeteredModels(inner, "gemini")

    with tracing.get_tracer().start_as_current_span("request") as parent:
        models.generate_content(model="gemini-test", contents=PROMPT, config={"system_instruction": PROMPT})

    (span,) = _spans(exporter, "llm gemini-test")
    assert span.kind == SpanKind.CLIENT
    assert span.parent.span_id == parent.get_span_context().span_id
    assert span.attributes["gen_ai.system"] == "gcp.gemini"
    assert span.attributes["gen_ai.request.model"] == "gemini-test"
    assert span.attributes["gen_ai.usage.input_tokens"] == 100
    assert span.attributes["gen_ai.usage.output_tokens"] == 25
    assert span.status.status_code != StatusCode.ERROR
    _no_content(span)


def test_llm_span_error_status(exporter):
    inner = MagicMock()
    inner.generate_content.side_effect = TimeoutError(f"timed out on {PROMPT}")
    models = llm_provider._MeteredModels(inner, "openai")
    with pytest.raises(TimeoutError):
        models.generate_content(model="local-model", contents=PROMPT)
    (span,) = _spans(exporter, "llm local-model")
    assert span.status.status_code == StatusCode.ERROR
    assert span.attributes["error.type"] == "TimeoutError"
    assert span.attributes["gen_ai.system"] == "openai"
    _no_content(span)


def test_llm_stream_span_ends_once_with_usage(exporter):
    usage = SimpleNamespace(prompt_token_count=9, candidates_token_count=3, thoughts_token_count=None)
    chunks = [SimpleNamespace(usage_metadata=None, text=COMPLETION), SimpleNamespace(usage_metadata=usage, text="")]
    inner = MagicMock()
    inner.generate_content_stream.return_value = iter(chunks)
    models = llm_provider._MeteredModels(inner, "gemini")

    assert list(models.generate_content_stream(model="gemini-stream", contents=PROMPT)) == chunks
    (span,) = _spans(exporter, "llm gemini-stream")
    assert span.attributes["app.llm.stream"] is True
    assert span.attributes["gen_ai.usage.input_tokens"] == 9
    assert span.attributes["gen_ai.usage.output_tokens"] == 3
    _no_content(span)


def test_llm_stream_closed_early_still_ends_the_span(exporter):
    inner = MagicMock()
    inner.generate_content_stream.return_value = iter([SimpleNamespace(usage_metadata=None)] * 3)
    models = llm_provider._MeteredModels(inner, "gemini")
    gen = models.generate_content_stream(model="gemini-early", contents="x")
    next(gen)
    gen.close()
    assert len(_spans(exporter, "llm gemini-early")) == 1


def test_llm_stream_error(exporter):
    def broken():
        yield SimpleNamespace(usage_metadata=None)
        raise ConnectionError("dropped")

    inner = MagicMock()
    inner.generate_content_stream.return_value = broken()
    models = llm_provider._MeteredModels(inner, "gemini")
    with pytest.raises(ConnectionError):
        list(models.generate_content_stream(model="gemini-broken", contents="x"))
    (span,) = _spans(exporter, "llm gemini-broken")
    assert span.status.status_code == StatusCode.ERROR


def test_llm_calls_work_untraced():
    tracing.reset_for_tests()
    inner = MagicMock()
    inner.generate_content.return_value = SimpleNamespace(usage_metadata=None)
    assert llm_provider._MeteredModels(inner, "gemini").generate_content(model="m", contents="x") is not None


# --- Redaction --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url, secret",
    [
        ("https://www.strava.com/oauth/token?client_id=1&client_secret=S3CR3T&code=C0DE&grant_type=authorization_code", "S3CR3T"),
        ("https://www.strava.com/oauth/token?client_id=1&client_secret=S3CR3T&code=C0DE", "C0DE"),
        ("https://api.prod.whoop.com/oauth/oauth2/token?refresh_token=RT123&scope=offline", "RT123"),
        ("https://x.example/api?access_token=AT123", "AT123"),
        ("https://x.example/api?api_key=K1&apiKey=K2", "K1"),
        ("https://x.example/api?api_key=K1&apiKey=K2", "K2"),
        ("https://generativelanguage.googleapis.com/v1/models?key=GKEY", "GKEY"),
        ("https://x.example/s3?X-Amz-Signature=SIG1&signature=SIG2", "SIG2"),
        ("https://x.example/login?password=hunter2", "hunter2"),
        ("https://x.example/cb?state=ST4TE", "ST4TE"),
        ("https://user:PASSW0RD@x.example/path", "PASSW0RD"),
        ("/api/v1/sync/strava/callback?code=C0DE&scope=read", "C0DE"),
        ("https://x.example/cb#access_token=FRAG", "FRAG"),
        ("https://x.example/webhook?hub.verify_token=VT&hub.mode=subscribe", "VT"),
    ],
)
def test_redact_url_removes_secrets(url, secret):
    out = tracing.redact_url(url)
    assert secret not in out
    assert "REDACTED" in out


def test_redact_url_keeps_harmless_params_and_shape():
    url = "https://www.strava.com/api/v3/athlete/activities?page=2&per_page=50&after=1700000000"
    assert tracing.redact_url(url) == url
    out = tracing.redact_url("https://x.example/p?page=1&code=abc&per_page=5")
    assert out == "https://x.example/p?page=1&code=REDACTED&per_page=5"
    assert tracing.redact_query("a=1&token=x&b") == "a=1&token=REDACTED&b"
    assert tracing.redact_url("") == ""


def test_safe_text_redacts_urls_and_tokens():
    text = "Client error '401' for url 'https://x.example/t?code=ABC&page=1' Bearer abcdefghijklmnop"
    out = tracing.safe_text(text)
    assert "ABC" not in out and "abcdefghijklmnop" not in out
    assert "page=1" in out


class _FakePool:
    """Stands in for httpcore's connection pool so the real (instrumented) HTTPTransport
    runs without a network."""

    def __init__(self):
        self.requests = []

    def handle_request(self, request):
        self.requests.append(request)
        return httpcore.Response(200, headers=[(b"content-type", b"text/plain")], content=b"ok")

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None


def test_httpx_client_span_url_is_redacted(exporter):
    transport = httpx.HTTPTransport()
    pool = _FakePool()
    transport._pool = pool
    with httpx.Client(transport=transport) as client:
        resp = client.post(
            "https://www.strava.com/oauth/token?client_id=7&client_secret=TOPSECRET&code=AUTHCODE&grant_type=authorization_code",
            headers={"Authorization": "Bearer HEADERTOKEN123"},
            content=b"refresh_token=BODYTOKEN",
        )
    assert resp.status_code == 200
    # The real request still went out with the real values; only the span is scrubbed.
    assert b"TOPSECRET" in bytes(pool.requests[0].url.target)

    (span,) = [s for s in _spans(exporter) if s.kind == SpanKind.CLIENT]
    url = span.attributes.get("url.full") or span.attributes.get("http.url")
    assert url.startswith("https://www.strava.com/oauth/token?")
    assert "client_id=7" in url and "grant_type=authorization_code" in url
    blob = json.dumps({k: str(v) for k, v in span.attributes.items()})
    for secret in ("TOPSECRET", "AUTHCODE", "HEADERTOKEN123", "BODYTOKEN"):
        assert secret not in blob


def test_redacting_processor_scrubs_any_span_at_start(exporter):
    span = tracing.get_tracer().start_span(
        "manual",
        attributes={"http.url": "https://x.example/?token=T1", "url.query": "a=1&code=C1", "http.target": "/cb?code=C2"},
    )
    span.end()
    (done,) = _spans(exporter, "manual")
    assert done.attributes["http.url"] == "https://x.example/?token=REDACTED"
    assert done.attributes["url.query"] == "a=1&code=REDACTED"
    assert done.attributes["http.target"] == "/cb?code=REDACTED"


# --- Enable / disable -------------------------------------------------------------------------


def test_configure_is_a_noop_without_the_endpoint(monkeypatch):
    tracing.reset_for_tests()
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    built = MagicMock()
    monkeypatch.setattr(tracing, "_build_provider", built)
    app = FastAPI()
    assert tracing.configure_tracing(app) is False
    assert not tracing.is_enabled()
    built.assert_not_called()
    assert not getattr(app, "_is_instrumented_by_opentelemetry", False)


def test_configure_is_a_noop_when_sdk_disabled(monkeypatch):
    tracing.reset_for_tests()
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://tempo.invalid:4318")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    assert tracing.tracing_enabled_by_env() is False
    assert tracing.configure_tracing(FastAPI()) is False


def test_the_real_app_is_not_instrumented_in_tests():
    from app.main import app

    assert not getattr(app, "_is_instrumented_by_opentelemetry", False)


def test_configure_from_env_builds_and_installs_a_provider(monkeypatch):
    tracing.reset_for_tests()
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://tempo.invalid:4318")
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    provider = TracerProvider()
    monkeypatch.setattr(tracing, "_build_provider", lambda: provider)
    installed = MagicMock()
    monkeypatch.setattr(tracing.trace, "set_tracer_provider", installed)
    try:
        app = FastAPI()
        assert tracing.configure_tracing(app) is True
        installed.assert_called_once_with(provider)
        assert tracing.is_enabled()
        assert getattr(app, "_is_instrumented_by_opentelemetry", False)
        tracing.shutdown_tracing()  # we own it: flushed and shut down
    finally:
        tracing.reset_for_tests()


def test_build_provider_uses_env_endpoint_and_resource(monkeypatch):
    from app.config import settings

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://tempo.invalid:4318")
    monkeypatch.delenv("OTEL_SERVICE_NAME", raising=False)
    monkeypatch.delenv("OTEL_RESOURCE_ATTRIBUTES", raising=False)
    monkeypatch.setenv("HOSTNAME", "astraphe-api-abc123")
    provider = tracing._build_provider()
    try:
        attrs = provider.resource.attributes
        assert attrs["service.name"] == "astraphe-api"
        assert attrs["service.version"] == settings.APP_VERSION
        assert attrs["deployment.environment"] == settings.APP_ENV
        assert attrs["k8s.pod.name"] == "astraphe-api-abc123"
        # Default sampler: parent-based, always on.
        assert "ParentBased" in type(provider.sampler).__name__
    finally:
        provider.shutdown()


def test_service_name_from_env(monkeypatch):
    monkeypatch.setenv("OTEL_SERVICE_NAME", "astraphe-api-canary")
    assert tracing.build_resource().attributes["service.name"] == "astraphe-api-canary"
