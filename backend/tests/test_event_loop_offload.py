"""Blocking DB / push / model work in async handlers runs in worker threads, never on the
event loop, and long model calls use their own pool (app/core/executors.py)."""

from __future__ import annotations

import asyncio
import threading
import time
from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

from app.core import executors, metrics
from app.routers import coach as coach_router
from app.routers import sync as sync_router


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


class _Recorder:
    """Records, per call name, whether it ran on an event loop and in which thread."""

    def __init__(self):
        self.calls: list[tuple[str, bool, str]] = []

    def wrap(self, name, fn=None, ret=None):
        def _inner(*args, **kwargs):
            self.calls.append((name, _on_event_loop(), threading.current_thread().name))
            return fn(*args, **kwargs) if fn else ret

        return _inner

    def names(self):
        return [c[0] for c in self.calls]

    def assert_off_loop(self):
        assert self.calls, "nothing recorded"
        on_loop = [c for c in self.calls if c[1]]
        assert not on_loop, f"ran on the event loop: {on_loop}"


def test_async_send_runs_db_work_in_one_worker_thread(coach_client, fake_db):
    rec = _Recorder()
    with patch.object(coach_router, "_run_coach_response_and_notify", AsyncMock()), patch.object(
        coach_router, "_require_own_conversation", rec.wrap("own", coach_router._require_own_conversation)
    ), patch.object(
        coach_router, "_create_conversation", rec.wrap("create", coach_router._create_conversation)
    ), patch.object(
        coach_router, "_insert_message", rec.wrap("insert", coach_router._insert_message)
    ):
        res = coach_client.post("/v1/coach/message/async", json={"message": "How was my ride?"})
    assert res.status_code == 200
    assert res.json()["status"] == "pending"
    assert rec.names() == ["own", "create", "insert"]
    rec.assert_off_loop()
    # Collapsed into a single to_thread hop: all three in the same worker thread.
    assert len({c[2] for c in rec.calls}) == 1


def test_async_send_uses_start_user_turn_helper(coach_client, fake_db):
    with patch.object(coach_router, "_run_coach_response_and_notify", AsyncMock()), patch.object(
        coach_router, "_start_user_turn", return_value="00000000-0000-4000-8000-000000000c09"
    ) as helper, patch.object(coach_router.asyncio, "to_thread", wraps=asyncio.to_thread) as to_thread:
        res = coach_client.post("/v1/coach/message/async", json={"message": "hi"})
    assert res.status_code == 200
    assert res.json()["conversation_id"] == "00000000-0000-4000-8000-000000000c09"
    helper.assert_called_once()
    assert any(c.args and c.args[0] is helper for c in to_thread.call_args_list)


def test_sync_send_runs_db_push_and_model_off_loop(coach_client, fake_db):
    rec = _Recorder()
    with patch.object(
        coach_router, "_insert_message", rec.wrap("insert")
    ), patch.object(
        coach_router, "get_coach_response", rec.wrap("model", ret=("Great ride!", []))
    ), patch.object(
        coach_router, "_load_conversation_history", rec.wrap("history", ret=[])
    ), patch.object(coach_router, "_run_memory_extraction", AsyncMock()), patch.object(
        coach_router, "_run_conversation_title", AsyncMock()
    ), patch.object(
        coach_router.coach_progress, "is_watching", AsyncMock(return_value=False)
    ), patch("app.services.push.send_push_to_athlete", rec.wrap("push", ret=1)):
        res = coach_client.post("/v1/coach/message", json={"message": "How was my ride?"})
    assert res.status_code == 200
    assert res.json()["reply"] == "Great ride!"
    rec.assert_off_loop()
    assert set(rec.names()) >= {"insert", "model", "history", "push"}
    model_thread = next(c[2] for c in rec.calls if c[0] == "model")
    assert model_thread.startswith("llm"), model_thread


def test_sync_send_foreign_conversation_still_404s(coach_client, fake_db):
    from fastapi import HTTPException

    with patch.object(
        coach_router, "_require_own_conversation", side_effect=HTTPException(status_code=404, detail="Conversation not found")
    ), patch.object(coach_router, "get_coach_response") as model:
        res = coach_client.post(
            "/v1/coach/message",
            json={"conversation_id": "00000000-0000-4000-8000-0000000000ff", "message": "hi"},
        )
    assert res.status_code == 404
    assert res.json()["detail"] == "Conversation not found"
    model.assert_not_called()


def test_sync_send_db_failure_is_still_a_500(coach_client, fake_db):
    with patch.object(coach_router, "_insert_message", side_effect=RuntimeError("db down")):
        res = coach_client.post("/v1/coach/message", json={"message": "hi"})
    assert res.status_code == 500
    assert res.json()["detail"] == "The coach couldn't reply. Please try again."


def test_background_reply_saves_and_pushes_off_loop():
    rec = _Recorder()
    with patch.object(coach_router, "get_coach_response", rec.wrap("model", ret=("Hi", []))), patch.object(
        coach_router, "_insert_message", rec.wrap("insert")
    ), patch.object(coach_router, "_load_conversation_history", return_value=[]), patch.object(
        coach_router, "_run_memory_extraction", AsyncMock()
    ), patch.object(coach_router, "_run_conversation_title", AsyncMock()), patch.object(
        coach_router.coach_progress, "is_watching", AsyncMock(return_value=False)
    ), patch("app.services.push.send_push_to_athlete", rec.wrap("push", ret=1)):
        asyncio.run(
            coach_router._run_coach_response_and_notify(
                "ath-1", "hi", 0.0, MagicMock(), "00000000-0000-4000-8000-000000000c01", "m", "m2", 0
            )
        )
    assert rec.names() == ["model", "insert", "push"]
    rec.assert_off_loop()


def test_whoop_recovery_retry_saves_biometrics_off_loop(monkeypatch):
    rec = _Recorder()

    async def fake_fetch(_token, _sleep_id):
        return {"score_state": "SCORED", "score": {"hrv_rmssd_milli": 31.8, "resting_heart_rate": 50}}

    async def instant_sleep(_sec):
        return None

    monkeypatch.setattr(sync_router.whoop, "fetch_recovery_for_sleep", fake_fetch)
    monkeypatch.setattr(sync_router, "WHOOP_RECOVERY_RETRY_DELAYS_SEC", (0,))
    monkeypatch.setattr(sync_router.asyncio, "sleep", instant_sleep)
    monkeypatch.setattr(sync_router, "process_and_save_biometrics", rec.wrap("save"))
    asyncio.run(
        sync_router._whoop_retry_recovery_vitals(
            "athlete-1", "sleep-1", date(2026, 5, 21), "access", None, "whoop-user-1", object()
        )
    )
    assert rec.names() == ["save"]
    rec.assert_off_loop()


# --- executors ------------------------------------------------------------------------------


def test_run_llm_blocking_uses_llm_pool_and_survives_shutdown():
    async def _thread_name():
        return await executors.run_llm_blocking(lambda: threading.current_thread().name)

    assert asyncio.run(_thread_name()).startswith("llm")
    executors.shutdown_executors()
    # A restarted app in the same process (tests, reloads) gets a fresh pool.
    assert asyncio.run(_thread_name()).startswith("llm")


def test_configure_default_executor_is_opt_in(monkeypatch):
    async def _run():
        return executors.configure_default_executor()

    monkeypatch.setattr(executors.settings, "DEFAULT_EXECUTOR_WORKERS", 0)
    assert asyncio.run(_run()) is None
    monkeypatch.setattr(executors.settings, "DEFAULT_EXECUTOR_WORKERS", 3)
    assert asyncio.run(_run()) == 3


# --- event loop lag gauge -------------------------------------------------------------------


def test_loop_lag_monitor_starts_samples_and_stops():
    async def _run():
        task = metrics.start_loop_lag_monitor(interval=0.01)
        assert metrics.start_loop_lag_monitor(interval=0.01) is task  # idempotent
        await asyncio.sleep(0.03)
        time.sleep(0.1)  # block the loop: the next sample sees it
        await asyncio.sleep(0.03)
        lag_max = metrics.EVENT_LOOP_LAG_MAX._value.get()
        await metrics.stop_loop_lag_monitor()
        await metrics.stop_loop_lag_monitor()  # no-op when already stopped
        return task, lag_max

    task, lag_max = asyncio.run(_run())
    assert task.cancelled()
    assert lag_max >= 0.05
    assert metrics._loop_lag_task is None


# --- review follow-ups ----------------------------------------------------------------------


def test_init_firebase_concurrent_cold_start_initializes_once(monkeypatch):
    """Pushes now run in worker threads: two cold inits at once must both succeed and
    call initialize_app once (the second used to raise "already exists" -> push dropped)."""
    import json
    from concurrent.futures import ThreadPoolExecutor

    import firebase_admin
    from firebase_admin import credentials

    from app.config import settings
    from app.services import push as push_module

    apps: dict = {}
    init_calls: list = []

    def fake_initialize_app(cred):
        time.sleep(0.05)  # widen the window, like parsing a real certificate
        if apps:
            raise ValueError("The default Firebase app already exists.")
        init_calls.append(cred)
        apps["[DEFAULT]"] = object()

    monkeypatch.setattr(push_module, "_firebase_ready", False)
    monkeypatch.setattr(settings, "FCM_SERVICE_ACCOUNT_JSON", json.dumps({"type": "service_account"}))
    monkeypatch.setattr(firebase_admin, "_apps", apps)
    monkeypatch.setattr(firebase_admin, "initialize_app", fake_initialize_app)
    monkeypatch.setattr(credentials, "Certificate", lambda info: object())

    barrier = threading.Barrier(4)

    def _init():
        barrier.wait()
        return push_module._init_firebase()

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: _init(), range(4)))
    assert results == [True, True, True, True]
    assert len(init_calls) == 1


def test_send_push_to_athlete_async_accepts_positional_args():
    with patch("app.services.push.send_push_to_athlete", return_value=2) as send:
        from app.services.push import send_push_to_athlete_async

        assert asyncio.run(send_push_to_athlete_async("ath", "T", "B", None, notification_type="reply")) == 2
    send.assert_called_once_with("ath", "T", "B", None, notification_type="reply")


def test_loop_lag_max_window_covers_a_scrape_interval():
    assert metrics.LOOP_LAG_WINDOW_SEC >= 60


def test_loop_lag_monitor_restarts_after_a_loop_ended_without_stopping_it():
    async def _start_only():
        return metrics.start_loop_lag_monitor(interval=0.01)

    loop1 = asyncio.new_event_loop()
    try:
        stale = loop1.run_until_complete(_start_only())
    finally:
        loop1.close()  # closed with the sampler still pending
    assert not stale.done()

    async def _second_loop():
        task = metrics.start_loop_lag_monitor(interval=0.01)
        await asyncio.sleep(0.03)
        running = not task.done()
        await metrics.stop_loop_lag_monitor()
        return task, running

    task, running = asyncio.run(_second_loop())
    assert task is not stale and running and task.cancelled()


def test_stop_loop_lag_monitor_ignores_a_task_from_a_closed_loop():
    async def _start_only():
        return metrics.start_loop_lag_monitor(interval=0.01)

    loop1 = asyncio.new_event_loop()
    try:
        loop1.run_until_complete(_start_only())
    finally:
        loop1.close()
    asyncio.run(metrics.stop_loop_lag_monitor())  # must not raise "Event loop is closed"
    assert metrics._loop_lag_task is None
