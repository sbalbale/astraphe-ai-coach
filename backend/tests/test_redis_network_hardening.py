"""U19: Redis password handling, fresh admin checks and the production edge-enforce check."""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app import dependencies as deps
from app.config import settings
from app.core import redis as redis_module


@pytest.fixture(autouse=True)
def _reset_redis_singletons():
    redis_module._client = None
    redis_module._sync_client = None
    yield
    redis_module._client = None
    redis_module._sync_client = None


# ---------------------------------------------------------------------------
# REDIS_URL with a password
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url,expected",
    [
        (None, {}),
        ("", {}),
        ("redis://astraphe-redis:6379", {}),
        ("redis://:s3cret@astraphe-redis:6379/0", {"username": "default"}),
        ("redis://default:s3cret@astraphe-redis:6379", {}),
        ("rediss://app:s3cret@host:6380", {}),
        ("redis://:@astraphe-redis:6379", {}),  # empty password: no AUTH at all
        ("redis://onlyuser@astraphe-redis:6379", {}),
    ],
)
def test_redis_client_kwargs(url, expected):
    assert redis_module.redis_client_kwargs(url) == expected


def test_password_only_url_authenticates_as_default_user():
    # What redis-py actually sends: AUTH default <password> (works on Redis 6+ before and
    # after requirepass), not AUTH <password> (an error while Redis has no password).
    from redis import Redis

    url = "redis://:s3cret@astraphe-redis:6379/0"
    r = Redis.from_url(url, **redis_module.redis_client_kwargs(url))
    kw = r.connection_pool.connection_kwargs
    assert kw["username"] == "default" and kw["password"] == "s3cret"
    r.close()


def test_explicit_username_is_kept():
    from redis import Redis

    url = "redis://app:s3cret@astraphe-redis:6379/0"
    r = Redis.from_url(url, **redis_module.redis_client_kwargs(url))
    assert r.connection_pool.connection_kwargs["username"] == "app"
    r.close()


def test_get_redis_and_sync_client_pass_the_default_username(monkeypatch):
    monkeypatch.setattr(settings, "REDIS_URL", "redis://:s3cret@astraphe-redis:6379/0")
    with patch("redis.asyncio.Redis.from_url", return_value=MagicMock()) as async_from_url, patch(
        "redis.Redis.from_url", return_value=MagicMock()
    ) as sync_from_url:
        redis_module.get_redis()
        redis_module.get_sync_redis()
    assert async_from_url.call_args.kwargs["username"] == "default"
    assert sync_from_url.call_args.kwargs["username"] == "default"


def test_get_redis_without_password_sends_no_username(monkeypatch):
    monkeypatch.setattr(settings, "REDIS_URL", "redis://astraphe-redis:6379")
    with patch("redis.asyncio.Redis.from_url", return_value=MagicMock()) as from_url:
        redis_module.get_redis()
    assert "username" not in from_url.call_args.kwargs


def test_redis_url_has_password():
    assert redis_module.redis_url_has_password("redis://:pw@h:6379")
    assert redis_module.redis_url_has_password("redis://default:pw@h:6379")
    assert not redis_module.redis_url_has_password("redis://h:6379")
    assert not redis_module.redis_url_has_password(None)


# ---------------------------------------------------------------------------
# Startup checks (production)
# ---------------------------------------------------------------------------


@pytest.fixture
def production(monkeypatch):
    from app.services import token_crypto

    monkeypatch.setattr(settings, "APP_ENV", "production")
    monkeypatch.setattr(settings, "TEST_ATHLETE_ID", None)
    monkeypatch.setattr(settings, "WHOOP_WEBHOOK_SKIP_SIG_CHECK", False)
    monkeypatch.setattr(settings, "CLOUDFLARE_EDGE_SECRET", "edge-secret")
    monkeypatch.setattr(settings, "CLOUDFLARE_EDGE_ENFORCE", True)
    monkeypatch.setattr(settings, "CLOUDFLARE_EDGE_ENFORCE_REQUIRED", False)
    monkeypatch.setattr(settings, "REDIS_URL", "redis://:pw@astraphe-redis:6379")
    from cryptography.fernet import Fernet

    monkeypatch.setattr(settings, "OAUTH_TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "OAUTH_TOKEN_ENCRYPTION_KEYS_OLD", None)
    token_crypto._fernet.cache_clear()
    yield
    token_crypto._fernet.cache_clear()


def _startup():
    from app.main import validate_production_config

    asyncio.run(validate_production_config())


def _security_errors(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR and "SECURITY" in r.getMessage()]


def test_production_with_enforce_and_redis_password_is_quiet(production, caplog):
    with caplog.at_level(logging.ERROR):
        _startup()
    assert _security_errors(caplog) == []


def test_production_without_edge_enforce_logs_a_loud_error_but_starts(production, monkeypatch, caplog):
    monkeypatch.setattr(settings, "CLOUDFLARE_EDGE_ENFORCE", False)
    with caplog.at_level(logging.ERROR):
        _startup()
    assert any("CLOUDFLARE_EDGE_ENFORCE is off in production" in m for m in _security_errors(caplog))


def test_production_without_edge_enforce_refuses_when_required(production, monkeypatch):
    monkeypatch.setattr(settings, "CLOUDFLARE_EDGE_ENFORCE", False)
    monkeypatch.setattr(settings, "CLOUDFLARE_EDGE_ENFORCE_REQUIRED", True)
    with pytest.raises(RuntimeError, match="CLOUDFLARE_EDGE_ENFORCE_REQUIRED"):
        _startup()


def test_development_without_edge_enforce_is_fine(production, monkeypatch, caplog):
    monkeypatch.setattr(settings, "APP_ENV", "development")
    monkeypatch.setattr(settings, "CLOUDFLARE_EDGE_ENFORCE", False)
    monkeypatch.setattr(settings, "CLOUDFLARE_EDGE_ENFORCE_REQUIRED", True)
    with caplog.at_level(logging.ERROR):
        _startup()
    assert _security_errors(caplog) == []


def test_production_redis_without_password_logs_an_error(production, monkeypatch, caplog):
    monkeypatch.setattr(settings, "REDIS_URL", "redis://astraphe-redis:6379")
    with caplog.at_level(logging.ERROR):
        _startup()
    msgs = _security_errors(caplog)
    assert any("REDIS_URL has no password" in m for m in msgs)
    assert not any("pw" in m for m in msgs)


# ---------------------------------------------------------------------------
# is_admin is never cached
# ---------------------------------------------------------------------------


def _gotrue(app_meta, user_id="user-1"):
    return AsyncMock(return_value=SimpleNamespace(user=SimpleNamespace(id=user_id, app_metadata=app_meta)))


def test_require_fresh_admin_passes_an_admin(monkeypatch):
    monkeypatch.setattr(deps, "_auth_get_user", _gotrue({"is_admin": True}))
    assert asyncio.run(deps.require_fresh_admin("tok", object())) == "user-1"


@pytest.mark.parametrize("meta", [{}, {"is_admin": False}, {"tier": "premium"}])
def test_require_fresh_admin_rejects_non_admins(monkeypatch, meta):
    monkeypatch.setattr(deps, "_auth_get_user", _gotrue(meta))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(deps.require_fresh_admin("tok", object()))
    assert exc.value.status_code == 403


def test_require_fresh_admin_asks_gotrue_every_time(monkeypatch):
    gotrue = _gotrue({"is_admin": True})
    monkeypatch.setattr(deps, "_auth_get_user", gotrue)
    asyncio.run(deps.require_fresh_admin("tok", object()))
    gotrue.return_value = SimpleNamespace(user=SimpleNamespace(id="user-1", app_metadata={"is_admin": False}))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(deps.require_fresh_admin("tok", object()))
    assert exc.value.status_code == 403
    assert gotrue.await_count == 2


def test_require_fresh_admin_bad_token_is_401(monkeypatch):
    monkeypatch.setattr(deps, "_auth_get_user", AsyncMock(side_effect=RuntimeError("invalid JWT: expired")))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(deps.require_fresh_admin("tok", object()))
    assert exc.value.status_code == 401


def test_require_fresh_admin_gotrue_outage_is_503(monkeypatch):
    monkeypatch.setattr(deps, "_auth_get_user", AsyncMock(side_effect=TimeoutError()))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(deps.require_fresh_admin("tok", object()))
    assert exc.value.status_code == 503


def test_require_fresh_admin_rejects_third_party_tokens(monkeypatch):
    import jwt

    monkeypatch.setattr(deps, "_auth_get_user", _gotrue({"is_admin": True}))
    token = jwt.encode({"sub": "user-1", "client_id": "mcp-client"}, "k" * 32, algorithm="HS256")
    with pytest.raises(HTTPException) as exc:
        asyncio.run(deps.require_fresh_admin(token, object()))
    assert exc.value.status_code == 403


def test_is_admin_is_not_in_the_cached_fields():
    assert "is_admin" not in deps._USER_CONFIG_META_KEYS
    assert "is_admin" not in deps._cacheable_meta({"is_admin": True, "tier": "premium"})


def test_production_garmin_lifecycle_token_unset_warns(production, monkeypatch, caplog):
    """The lifecycle URLs then still use the legacy GARMIN_WEBHOOK_SECRET; say so at startup."""
    monkeypatch.setattr(settings, "GARMIN_WEBHOOK_SECRET", "hmac-key")
    monkeypatch.setattr(settings, "GARMIN_LIFECYCLE_PATH_TOKEN", None)
    with caplog.at_level(logging.WARNING):
        _startup()
    assert any("GARMIN_LIFECYCLE_PATH_TOKEN is unset" in r.getMessage() for r in caplog.records)

    caplog.clear()
    monkeypatch.setattr(settings, "GARMIN_LIFECYCLE_PATH_TOKEN", "lifecycle-token")
    with caplog.at_level(logging.WARNING):
        _startup()
    assert not any("GARMIN_LIFECYCLE_PATH_TOKEN" in r.getMessage() for r in caplog.records)
