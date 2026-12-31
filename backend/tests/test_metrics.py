"""Prometheus metrics (app/core/metrics.py). The registry is process-global, so every test
reads a value before and after and asserts on the delta."""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

from app.core import metrics
from app.core.request_context import RequestContextMiddleware
from app.services import background, llm_provider


def _value(name: str, **labels) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


@pytest.fixture
def metered_app():
    app = FastAPI()
    app.add_middleware(RequestContextMiddleware)

    @app.get("/__m__/items/{item_id}")
    async def item(item_id: str):
        return {"id": item_id}

    @app.get("/__m__/boom")
    async def boom():
        raise RuntimeError("kaboom")

    return app


# --- HTTP ------------------------------------------------------------------------------------


def test_request_counter_and_histogram_use_the_route_template(metered_app):
    route = "/__m__/items/{item_id}"
    before_count = _value("astraphe_http_requests_total", method="GET", route=route, status="200")
    before_hist = _value("astraphe_http_request_duration_seconds_count", method="GET", route=route)

    client = TestClient(metered_app)
    assert client.get("/__m__/items/abc").status_code == 200
    assert client.get("/__m__/items/def").status_code == 200

    assert _value("astraphe_http_requests_total", method="GET", route=route, status="200") - before_count == 2
    assert _value("astraphe_http_request_duration_seconds_count", method="GET", route=route) - before_hist == 2
    # The raw path never becomes a label.
    assert REGISTRY.get_sample_value(
        "astraphe_http_requests_total", {"method": "GET", "route": "/__m__/items/abc", "status": "200"}
    ) is None
    assert _value("astraphe_http_requests_in_progress") == 0


def test_unmatched_routes_share_one_label(metered_app):
    before = _value("astraphe_http_requests_total", method="GET", route="unmatched", status="404")
    client = TestClient(metered_app)
    client.get("/__m__/nope/1")
    client.get("/wp-login.php")
    assert _value("astraphe_http_requests_total", method="GET", route="unmatched", status="404") - before == 2
    assert REGISTRY.get_sample_value(
        "astraphe_http_requests_total", {"method": "GET", "route": "/wp-login.php", "status": "404"}
    ) is None


def test_unhandled_exception_is_counted_as_500(metered_app):
    before = _value("astraphe_http_requests_total", method="GET", route="/__m__/boom", status="500")
    res = TestClient(metered_app, raise_server_exceptions=False).get("/__m__/boom")
    assert res.status_code == 500
    assert _value("astraphe_http_requests_total", method="GET", route="/__m__/boom", status="500") - before == 1
    assert _value("astraphe_http_requests_in_progress") == 0


def test_unusual_methods_collapse_to_other():
    before = _value("astraphe_http_requests_total", method="OTHER", route="unmatched", status="405")
    metrics.record_http_request("PROPFIND", "unmatched", 405, 0.001)
    assert _value("astraphe_http_requests_total", method="OTHER", route="unmatched", status="405") - before == 1


def test_fastapi_app_has_no_metrics_route():
    from app.main import app

    paths = {getattr(r, "path", None) for r in app.routes}
    assert not any(p and "metrics" in p for p in paths)


# --- Background tasks ------------------------------------------------------------------------


def test_spawn_records_success_and_error():
    async def ok():
        return 1

    async def bad():
        raise ValueError("x")

    def runs(task, outcome):
        return _value("astraphe_background_task_runs_total", task=task, outcome=outcome)

    before_ok, before_err = runs("__m__.ok", "success"), runs("__m__.bad", "error")
    before_dur = _value("astraphe_background_task_duration_seconds_count", task="__m__.ok")

    async def main():
        t1 = background.spawn(ok(), job="__m__.ok")
        t2 = background.spawn(bad(), job="__m__.bad")
        await asyncio.gather(t1, t2, return_exceptions=True)
        await asyncio.sleep(0)  # let done callbacks run

    asyncio.run(main())

    assert runs("__m__.ok", "success") - before_ok == 1
    assert runs("__m__.bad", "error") - before_err == 1
    assert _value("astraphe_background_task_duration_seconds_count", task="__m__.ok") - before_dur == 1
    assert _value("astraphe_background_tasks_in_progress", task="__m__.ok") == 0


def test_spawn_records_cancellation():
    async def forever():
        await asyncio.sleep(3600)

    before = _value("astraphe_background_task_runs_total", task="__m__.forever", outcome="cancelled")

    async def main():
        t = background.spawn(forever(), job="__m__.forever")
        await asyncio.sleep(0)
        assert _value("astraphe_background_tasks_in_progress", task="__m__.forever") == 1
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)

    asyncio.run(main())
    assert _value("astraphe_background_task_runs_total", task="__m__.forever", outcome="cancelled") - before == 1
    assert _value("astraphe_background_tasks_in_progress", task="__m__.forever") == 0


def test_spawn_task_label_defaults_to_the_coroutine_name():
    async def named_job():
        return None

    label = named_job.__qualname__
    before = _value("astraphe_background_task_runs_total", task=label, outcome="success")

    async def main():
        await background.spawn(named_job())

    asyncio.run(main())
    assert _value("astraphe_background_task_runs_total", task=label, outcome="success") - before == 1


def test_spawn_works_with_a_mocked_create_task():
    async def job():
        return None

    coro = job()
    with patch.object(background.asyncio, "create_task") as create_task:
        result = background.spawn(coro, job="__m__.mocked")
    create_task.assert_called_once()
    assert result is create_task.return_value
    # Never awaited: close both so no "never awaited" warning leaks into other tests.
    create_task.call_args.args[0].close()
    coro.close()


# --- Loops -----------------------------------------------------------------------------------


def test_loop_iteration_success_and_error():
    def it(outcome):
        return _value("astraphe_loop_iterations_total", loop="__m__", outcome=outcome)

    before_ok, before_err = it("success"), it("error")

    with metrics.loop_iteration("__m__"):
        pass
    stamp = _value("astraphe_loop_last_success_timestamp_seconds", loop="__m__")
    assert stamp > 0

    with pytest.raises(RuntimeError):
        with metrics.loop_iteration("__m__"):
            raise RuntimeError("tick failed")

    assert it("success") - before_ok == 1
    assert it("error") - before_err == 1
    # A failed iteration doesn't move the last-success time.
    assert _value("astraphe_loop_last_success_timestamp_seconds", loop="__m__") == stamp


def test_token_refresh_loop_records_an_iteration(monkeypatch):
    from app.services import token_refresh

    async def tick():
        return None

    async def stop(_sec):
        raise asyncio.CancelledError

    monkeypatch.setattr(token_refresh, "_refresh_expiring_whoop_tokens", tick)
    monkeypatch.setattr(token_refresh.asyncio, "sleep", stop)
    before = _value("astraphe_loop_iterations_total", loop="token_refresh", outcome="success")
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(token_refresh.token_refresh_loop())
    assert _value("astraphe_loop_iterations_total", loop="token_refresh", outcome="success") - before == 1


# --- LLM -------------------------------------------------------------------------------------


def _llm(name, **labels):
    return _value(name, **labels)


def test_llm_success_records_duration_and_gemini_tokens():
    usage = SimpleNamespace(prompt_token_count=100, candidates_token_count=20, thoughts_token_count=5)
    inner = MagicMock()
    inner.generate_content.return_value = SimpleNamespace(usage_metadata=usage)
    models = llm_provider._MeteredModels(inner, "gemini")
    labels = dict(provider="gemini", model="__m__-model")

    before = _llm("astraphe_llm_requests_total", outcome="success", **labels)
    before_dur = _llm("astraphe_llm_request_duration_seconds_count", **labels)
    before_p = _llm("astraphe_llm_tokens_total", kind="prompt", **labels)
    before_c = _llm("astraphe_llm_tokens_total", kind="completion", **labels)

    models.generate_content(model="__m__-model", contents="hi")

    assert _llm("astraphe_llm_requests_total", outcome="success", **labels) - before == 1
    assert _llm("astraphe_llm_request_duration_seconds_count", **labels) - before_dur == 1
    assert _llm("astraphe_llm_tokens_total", kind="prompt", **labels) - before_p == 100
    assert _llm("astraphe_llm_tokens_total", kind="completion", **labels) - before_c == 25


def test_llm_error_is_counted_and_reraised():
    inner = MagicMock()
    inner.generate_content.side_effect = TimeoutError("slow")
    models = llm_provider._MeteredModels(inner, "openai")
    labels = dict(provider="openai", model="__m__-err")
    before = _llm("astraphe_llm_requests_total", outcome="error", **labels)
    with pytest.raises(TimeoutError):
        models.generate_content(model="__m__-err", contents="hi")
    assert _llm("astraphe_llm_requests_total", outcome="error", **labels) - before == 1


def test_openai_shim_is_metered_with_its_usage_dict():
    client = llm_provider._OpenAICompatClient("http://localhost:1/v1", None)
    msg = SimpleNamespace(content="ok", tool_calls=None, reasoning_content=None)
    resp = SimpleNamespace(
        choices=[SimpleNamespace(message=msg)],
        usage=SimpleNamespace(prompt_tokens=40, completion_tokens=7, prompt_tokens_details=None),
    )
    client._raw = MagicMock()
    client.models._inner._client = client._raw
    client._raw.chat.completions.create.return_value = resp
    labels = dict(provider="openai", model="__m__-local")
    before_c = _llm("astraphe_llm_tokens_total", kind="completion", **labels)

    out = client.models.generate_content(model="__m__-local", contents="hi")

    assert out.text == "ok"
    assert _llm("astraphe_llm_tokens_total", kind="completion", **labels) - before_c == 7


def test_gemini_client_stays_a_genai_client_and_is_metered(gemini_opt_in):
    llm_provider.get_llm_client.cache_clear()
    try:
        client = llm_provider.get_llm_client()
        assert type(client).__module__.startswith("google.genai")
        assert isinstance(client.models, llm_provider._MeteredModels)
        assert callable(client.models.embed_content)  # passthrough
    finally:
        llm_provider.get_llm_client.cache_clear()


def test_llm_stream_records_once_with_last_chunk_usage():
    usage = SimpleNamespace(prompt_token_count=9, candidates_token_count=3, thoughts_token_count=None)
    chunks = [SimpleNamespace(usage_metadata=None), SimpleNamespace(usage_metadata=usage)]
    inner = MagicMock()
    inner.generate_content_stream.return_value = iter(chunks)
    models = llm_provider._MeteredModels(inner, "gemini")
    labels = dict(provider="gemini", model="__m__-stream")
    before = _llm("astraphe_llm_requests_total", outcome="success", **labels)
    before_p = _llm("astraphe_llm_tokens_total", kind="prompt", **labels)

    assert list(models.generate_content_stream(model="__m__-stream", contents="x")) == chunks

    assert _llm("astraphe_llm_requests_total", outcome="success", **labels) - before == 1
    assert _llm("astraphe_llm_tokens_total", kind="prompt", **labels) - before_p == 9


# --- Server ----------------------------------------------------------------------------------


def test_metrics_port_defaults(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "METRICS_PORT", None)
    monkeypatch.setattr(settings, "APP_ENV", "development")
    assert metrics.metrics_port() == 0
    monkeypatch.setattr(settings, "APP_ENV", "production")
    assert metrics.metrics_port() == 9464
    monkeypatch.setattr(settings, "METRICS_PORT", 0)
    assert metrics.metrics_port() == 0
    monkeypatch.setattr(settings, "METRICS_PORT", 9999)
    assert metrics.metrics_port() == 9999


def test_start_metrics_server_disabled_and_idempotent(monkeypatch):
    calls = []
    monkeypatch.setattr(metrics, "start_http_server", lambda port: calls.append(port))
    monkeypatch.setattr(metrics, "_server_started", False)

    assert metrics.start_metrics_server(0) is False
    assert calls == []
    assert metrics.start_metrics_server(19464) is True
    assert metrics.start_metrics_server(19464) is True
    assert calls == [19464]


def test_start_metrics_server_port_in_use_only_warns(monkeypatch, caplog):
    # Simulated: on Windows SO_REUSEADDR would let a real second bind succeed.
    def taken(port):
        raise OSError(98, "Address already in use")

    monkeypatch.setattr(metrics, "start_http_server", taken)
    monkeypatch.setattr(metrics, "_server_started", False)
    assert metrics.start_metrics_server(19465) is False
    assert any("could not serve /metrics" in r.getMessage() for r in caplog.records)


def test_init_known_series_creates_label_sets_at_zero():
    # A series that first appears already at N reads as rate 0; known ones must exist at 0.
    metrics.init_known_series([("openai", "test-init-model"), ("gemini", None)])
    for outcome in ("success", "error"):
        assert REGISTRY.get_sample_value(
            "astraphe_llm_requests_total", {"provider": "openai", "model": "test-init-model", "outcome": outcome}
        ) == 0.0
    for kind in ("prompt", "completion"):
        assert REGISTRY.get_sample_value(
            "astraphe_llm_tokens_total", {"provider": "openai", "model": "test-init-model", "kind": kind}
        ) == 0.0
    assert REGISTRY.get_sample_value(
        "astraphe_llm_request_duration_seconds_count", {"provider": "openai", "model": "test-init-model"}
    ) == 0.0
    for loop in metrics.KNOWN_LOOPS:
        assert REGISTRY.get_sample_value("astraphe_loop_iterations_total", {"loop": loop, "outcome": "error"}) is not None


def test_known_llm_models_covers_chat_and_gemini_models(monkeypatch, gemini_opt_in):
    from app.config import settings

    monkeypatch.setattr(settings, "GEMINI_MODEL", "g-main")
    monkeypatch.setattr(settings, "GEMINI_FALLBACK_MODEL", "g-fallback")
    monkeypatch.setattr(settings, "GEMINI_ANALYSIS_MODEL", "g-fallback")
    monkeypatch.setattr(settings, "GEMINI_IMPORT_MODELS", "g-imp1, g-imp2")
    monkeypatch.setattr(settings, "CHAT_LLM_PROVIDER", "openai")
    monkeypatch.setattr(settings, "CHAT_MODEL", "local-chat")
    monkeypatch.setattr(settings, "OPENAI_API_BASE_URL", "http://llm.invalid/v1")
    assert llm_provider.known_llm_models() == [
        ("gemini", "g-fallback"), ("gemini", "g-imp1"), ("gemini", "g-imp2"), ("gemini", "g-main"), ("openai", "local-chat"),
    ]
    monkeypatch.setattr(settings, "CHAT_LLM_PROVIDER", None)
    assert ("openai", "local-chat") not in llm_provider.known_llm_models()


def test_known_llm_models_local_by_default(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "LLM_MODEL", "qwen-local")
    monkeypatch.setattr(settings, "CHAT_MODEL", "qwen-chat")
    assert llm_provider.known_llm_models() == [("openai", "qwen-chat"), ("openai", "qwen-local")]
