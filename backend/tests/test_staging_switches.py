"""The switches a staging API (sharing the production database) relies on so it never acts
for real users: BACKGROUND_LOOPS_ENABLED=false starts no loop or startup job, and
PUSH_DELIVERY_ENABLED=false sends no push. docs/PAYMENTS_TESTING.md."""
from __future__ import annotations

import ast
import asyncio
import inspect
from unittest.mock import MagicMock

import pytest

from app import main
from app.services import apple_iap, garmin_official, push
from app.services import stripe_client as sc


def _spawning_handlers() -> list[str]:
    """Names of the functions in main.py that call _spawn."""
    tree = ast.parse(inspect.getsource(main))
    out = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name != "_spawn":
            calls = [n for n in ast.walk(node) if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "_spawn"]
            if calls:
                out.append(node.name)
    return out


def test_every_spawning_startup_hook_checks_the_switch():
    names = _spawning_handlers()
    assert len(names) >= 10
    for name in names:
        assert "BACKGROUND_LOOPS_ENABLED" in inspect.getsource(getattr(main, name)), name


@pytest.fixture
def all_features_on(monkeypatch):
    s = main.settings
    for flag in ("STRAVA_ENABLED", "STRAVA_STARTUP_BACKFILL_ENABLED", "WHOOP_STARTUP_BACKFILL_ENABLED",
                 "GARMIN_CREDENTIAL_LOGIN_ENABLED", "NOTIFICATION_SCHEDULER_ENABLED", "RETENTION_JOB_ENABLED"):
        monkeypatch.setattr(s, flag, True)
    monkeypatch.setattr(garmin_official, "is_configured", lambda: True)
    monkeypatch.setattr(sc, "billing_enabled", lambda: True)
    monkeypatch.setattr(apple_iap, "enabled", lambda: True)
    spawned: list = []

    def fake_spawn(coro, **_k):
        spawned.append(getattr(coro, "__name__", coro))
        coro.close()

    monkeypatch.setattr(main, "_spawn", fake_spawn)
    return spawned


def _run_all_hooks():
    for name in _spawning_handlers():
        asyncio.run(getattr(main, name)())


def test_background_loops_off_starts_nothing(all_features_on, monkeypatch):
    monkeypatch.setattr(main.settings, "BACKGROUND_LOOPS_ENABLED", False)
    _run_all_hooks()
    assert all_features_on == []


def test_background_loops_on_starts_every_hook(all_features_on, monkeypatch):
    monkeypatch.setattr(main.settings, "BACKGROUND_LOOPS_ENABLED", True)
    _run_all_hooks()
    assert len(all_features_on) == len(_spawning_handlers())


def test_push_delivery_off_sends_nothing(monkeypatch):
    monkeypatch.setattr(main.settings, "PUSH_DELIVERY_ENABLED", False)
    db = MagicMock()
    assert push.send_push_to_athlete("ath-1", "t", "b", db, data={"type": "coach"}) == 0
    db.table.assert_not_called()


def test_startup_logs_switches_and_stripe_mode(monkeypatch, caplog):
    s = main.settings
    monkeypatch.setattr(s, "APP_ENV", "development")
    monkeypatch.setattr(s, "BACKGROUND_LOOPS_ENABLED", False)
    monkeypatch.setattr(s, "PUSH_DELIVERY_ENABLED", False)
    monkeypatch.setattr(s, "STRIPE_SECRET_KEY", "rk_test_x")
    monkeypatch.setattr(s, "STRIPE_WEBHOOK_SECRET", "whsec_x")
    monkeypatch.setattr(s, "STRIPE_PRICE_MONTHLY", "price_m")
    caplog.set_level("INFO")
    asyncio.run(main.validate_production_config())
    text = caplog.text
    assert "BACKGROUND_LOOPS_ENABLED=false" in text
    assert "PUSH_DELIVERY_ENABLED=false" in text
    assert "Stripe billing in TEST mode" in text


@pytest.mark.parametrize("key", ["rk_live_x", "sk_live_x", "weird_key"])
def test_require_test_mode_refuses_a_live_key(monkeypatch, key):
    monkeypatch.setattr(main.settings, "APP_ENV", "development")
    monkeypatch.setattr(main.settings, "STRIPE_REQUIRE_TEST_MODE", True)
    monkeypatch.setattr(main.settings, "STRIPE_SECRET_KEY", key)
    with pytest.raises(RuntimeError, match="STRIPE_REQUIRE_TEST_MODE"):
        asyncio.run(main.validate_production_config())


@pytest.mark.parametrize("key", ["rk_test_x", "sk_test_x", None])
def test_require_test_mode_accepts_a_test_key_or_none(monkeypatch, key):
    monkeypatch.setattr(main.settings, "APP_ENV", "development")
    monkeypatch.setattr(main.settings, "STRIPE_REQUIRE_TEST_MODE", True)
    monkeypatch.setattr(main.settings, "STRIPE_SECRET_KEY", key)
    asyncio.run(main.validate_production_config())
