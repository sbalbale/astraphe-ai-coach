"""Short-lived caches for get_user_config's GoTrue fields and the athlete timezone offset."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec

from app import dependencies as deps
from app.config import settings
from app.core import cache_invalidation
from app.services import time_utils

KEY = ec.generate_private_key(ec.SECP256R1())


@pytest.fixture(autouse=True)
def fake_jwks(monkeypatch):
    monkeypatch.setattr(
        deps, "_jwks", lambda: SimpleNamespace(get_signing_key_from_jwt=lambda t: SimpleNamespace(key=KEY.public_key()))
    )


@pytest.fixture(autouse=True)
def no_redis(monkeypatch):
    monkeypatch.setattr("app.core.redis.get_redis", lambda: None)
    monkeypatch.setattr("app.core.redis.get_sync_redis", lambda: None)


def _token(sub="user-1", session_id="sess-1"):
    claims = {
        "sub": sub, "aud": "authenticated", "role": "authenticated",
        "exp": int(time.time()) + 600, "session_id": session_id,
        "iss": f"{settings.SUPABASE_URL.rstrip('/')}/auth/v1",
    }
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, KEY, algorithm="ES256", headers={"kid": "k1"})


class _GoTrue:
    def __init__(self, app_meta=None, created_at=None, user_id="user-1"):
        self.calls = 0
        self.app_meta = app_meta if app_meta is not None else {"tier": "premium"}
        self.created_at = created_at
        self.user_id = user_id

    async def __call__(self, db, token):
        self.calls += 1
        return SimpleNamespace(
            user=SimpleNamespace(id=self.user_id, app_metadata=dict(self.app_meta), created_at=self.created_at)
        )


def _config(token=None):
    creds = SimpleNamespace(credentials=token or _token())
    return asyncio.run(deps.get_user_config(credentials=creds, db=object()))


class _FakeRedis:
    def __init__(self):
        self.data: dict = {}
        self.ttls: dict = {}

    async def get(self, key):
        v = self.data.get(key)
        return None if v is None else str(v)

    async def hmget(self, key, fields):  # used by the previous design; kept for the regression check
        h = self.data.get(key) or {}
        return [h.get(f) for f in fields]

    async def hget(self, key, field):
        return (self.data.get(key) or {}).get(field)

    async def hset(self, key, field, value):
        self.data.setdefault(key, {})[field] = value

    async def expire(self, key, ttl):
        self.ttls[key] = ttl
        return True

    async def delete(self, *keys):
        for k in keys:
            self.data.pop(k, None)

    async def incr(self, key):
        self.data[key] = int(self.data.get(key, 0)) + 1

    def pipeline(self, transaction=True):
        redis = self

        class _Pipe:
            def __init__(self):
                self.ops = []

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def __getattr__(self, name):
                return lambda *a, **k: self.ops.append((name, a, k))

            async def execute(self):
                return [await getattr(redis, name)(*a, **k) for name, a, k in self.ops]

        return _Pipe()


# --- user config ------------------------------------------------------------------------------


def test_gotrue_called_once_across_two_requests(monkeypatch):
    gotrue = _GoTrue({"tier": "premium", "gemini_model": "m1", "rate_limit_rpm": 7})
    monkeypatch.setattr(deps, "_auth_get_user", gotrue)
    first, second = _config(), _config()
    assert gotrue.calls == 1
    assert first == second
    assert second.tier == "premium" and second.gemini_model == "m1" and second.rate_limit_rpm == 7


def test_cache_expires(monkeypatch):
    gotrue = _GoTrue()
    monkeypatch.setattr(deps, "_auth_get_user", gotrue)
    _config()
    meta, created, gen, _exp = deps._user_config_cache["user-1"]["sess-1"]
    deps._user_config_cache["user-1"]["sess-1"] = (meta, created, gen, time.monotonic() - 1)
    _config()
    assert gotrue.calls == 2


def test_ttl_zero_disables_cache(monkeypatch):
    monkeypatch.setattr(settings, "USER_CONFIG_CACHE_TTL_SEC", 0)
    gotrue = _GoTrue()
    monkeypatch.setattr(deps, "_auth_get_user", gotrue)
    _config()
    _config()
    assert gotrue.calls == 2


def test_tokens_not_verified_locally_always_ask_gotrue(monkeypatch):
    gotrue = _GoTrue()
    monkeypatch.setattr(deps, "_auth_get_user", gotrue)
    _config("not-a-jwt")
    _config("not-a-jwt")
    assert gotrue.calls == 2
    assert deps._user_config_cache == {}


def test_tokens_without_session_id_always_ask_gotrue(monkeypatch):
    gotrue = _GoTrue()
    monkeypatch.setattr(deps, "_auth_get_user", gotrue)
    _config(_token(session_id=None))
    _config(_token(session_id=None))
    assert gotrue.calls == 2


def test_each_session_gets_its_own_gotrue_check(monkeypatch):
    # A signed-out session must not stay alive because another session keeps the cache warm.
    gotrue = _GoTrue()
    monkeypatch.setattr(deps, "_auth_get_user", gotrue)
    _config(_token(session_id="phone"))
    _config(_token(session_id="phone"))
    assert gotrue.calls == 1
    _config(_token(session_id="laptop"))
    assert gotrue.calls == 2


def test_users_are_cached_separately(monkeypatch):
    gotrue = _GoTrue({"tier": "premium"})
    monkeypatch.setattr(deps, "_auth_get_user", gotrue)
    assert _config(_token("user-1")).tier == "premium"
    gotrue.user_id, gotrue.app_meta = "user-2", {"tier": "free"}
    assert _config(_token("user-2")).tier == "free"
    assert _config(_token("user-1")).user_id == "user-1"
    assert gotrue.calls == 2


def test_gotrue_user_mismatch_is_not_cached(monkeypatch):
    gotrue = _GoTrue(user_id="someone-else")
    monkeypatch.setattr(deps, "_auth_get_user", gotrue)
    _config()
    assert deps._user_config_cache == {}


def test_trial_expiry_computed_fresh_from_cached_created_at(monkeypatch):
    # Trial with no explicit end: ends TRIAL_DAYS after signup. Cached while active,
    # then the clock passes the end and the cached entry must read as free.
    created = datetime.now(timezone.utc) - timedelta(days=13, hours=23, minutes=59)
    gotrue = _GoTrue({"tier": "trial"}, created_at=created)
    monkeypatch.setattr(deps, "_auth_get_user", gotrue)
    persisted: list[str] = []
    monkeypatch.setattr("app.services.tiers.persist_trial_expiry", lambda db, uid: persisted.append(uid))
    assert _config().tier == "trial"

    import app.services.tiers as tiers

    real_now = datetime.now(timezone.utc)

    class _Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return real_now + timedelta(minutes=5)

    monkeypatch.setattr(tiers, "datetime", _Later)
    assert _config().tier == "free"
    assert gotrue.calls == 1  # served from the cache, expiry still applied


def test_explicit_trial_end_in_cached_metadata(monkeypatch):
    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    gotrue = _GoTrue({"tier": "trial", "trial_ends_at": past})
    monkeypatch.setattr(deps, "_auth_get_user", gotrue)
    monkeypatch.setattr("app.services.tiers.persist_trial_expiry", lambda db, uid: None)
    assert _config().tier == "free"
    assert _config().tier == "free"
    assert gotrue.calls == 1


def test_third_party_tokens_rejected_on_cache_hit(monkeypatch):
    from fastapi import HTTPException

    gotrue = _GoTrue()
    monkeypatch.setattr(deps, "_auth_get_user", gotrue)
    _config()
    claims = {
        "sub": "user-1", "aud": "authenticated", "role": "authenticated",
        "exp": int(time.time()) + 600, "client_id": "mcp-client", "session_id": "sess-1",
        "iss": f"{settings.SUPABASE_URL.rstrip('/')}/auth/v1",
    }
    oauth_token = jwt.encode(claims, KEY, algorithm="ES256", headers={"kid": "k1"})
    with pytest.raises(HTTPException) as e:
        _config(oauth_token)
    assert e.value.status_code == 403
    assert gotrue.calls == 1  # rejected on the cache hit, without asking GoTrue


def test_invalidate_user_config_drops_entry(monkeypatch):
    gotrue = _GoTrue({"tier": "free"})
    monkeypatch.setattr(deps, "_auth_get_user", gotrue)
    assert _config().tier == "free"
    gotrue.app_meta = {"tier": "premium"}
    assert _config().tier == "free"  # cached
    asyncio.run(deps.invalidate_user_config("user-1"))
    assert _config().tier == "premium"
    assert gotrue.calls == 2


def test_redis_backed_cache_shared_and_invalidated(monkeypatch):
    redis = _FakeRedis()
    monkeypatch.setattr("app.core.redis.get_redis", lambda: redis)
    created = datetime(2026, 1, 1, tzinfo=timezone.utc)
    gotrue = _GoTrue({"tier": "premium"}, created_at=created)
    monkeypatch.setattr(deps, "_auth_get_user", gotrue)
    _config()
    assert "s:sess-1" in redis.data["user_config:user-1"]
    assert deps._user_config_cache == {}  # Redis is the only copy
    assert _config().tier == "premium"
    assert gotrue.calls == 1
    asyncio.run(deps.invalidate_user_config("user-1"))
    assert "user_config:user-1" not in redis.data
    _config()
    assert gotrue.calls == 2


def test_redis_payload_keeps_only_the_fields_get_user_config_reads(monkeypatch):
    import json

    redis = _FakeRedis()
    monkeypatch.setattr("app.core.redis.get_redis", lambda: redis)
    meta = {"tier": "premium", "is_admin": True, "rate_limit_rpm": 5, "provider": "email", "secret": "x"}
    monkeypatch.setattr(deps, "_auth_get_user", _GoTrue(meta))
    first = _config()
    stored = json.loads(redis.data["user_config:user-1"]["s:sess-1"])["app_metadata"]
    # is_admin is never cached: admin checks ask GoTrue (require_fresh_admin).
    assert stored == {"tier": "premium", "rate_limit_rpm": 5}
    assert first.is_admin is True
    cached = _config()
    assert cached.tier == first.tier and cached.rate_limit_rpm == first.rate_limit_rpm
    assert cached.is_admin is False


def test_redis_blip_never_serves_a_copy_another_replica_invalidated(monkeypatch):
    # Regression: this replica cached the user, another replica invalidated (Redis
    # only), then a Redis read error here must ask GoTrue, not serve a process copy.
    redis = _FakeRedis()
    monkeypatch.setattr("app.core.redis.get_redis", lambda: redis)
    gotrue = _GoTrue({"tier": "premium", "is_admin": True})
    monkeypatch.setattr(deps, "_auth_get_user", gotrue)
    _config()
    # The other replica's invalidate_user_config: same Redis, not this process.
    redis.data["user_config_ver:user-1"] = 1
    redis.data.pop("user_config:user-1", None)
    gotrue.app_meta = {"tier": "free"}

    async def down(*a, **k):
        raise ConnectionError("redis timeout")

    def down_pipe(*a, **k):
        raise ConnectionError("redis timeout")

    for name in ("get", "hget", "hmget"):
        monkeypatch.setattr(redis, name, down)
    monkeypatch.setattr(redis, "pipeline", down_pipe)
    cfg = _config()
    assert gotrue.calls == 2
    assert cfg.tier == "free" and cfg.is_admin is False


def test_clock_skew_and_hash_expiry_cant_resurrect_stale_read(monkeypatch):
    # Regression: the in-flight guard used wall clocks across replicas, and a store's
    # EXPIRE could drop the invalidation marker. Here the invalidating replica's clock
    # is 5 s behind the reader's, and the hash expires before the stale write lands.
    import time as time_mod

    redis = _FakeRedis()
    monkeypatch.setattr("app.core.redis.get_redis", lambda: redis)
    real_time = time_mod.time

    class _SlowGoTrue(_GoTrue):
        async def __call__(self, db, token):
            res = await super().__call__(db, token)
            if self.calls == 1:
                monkeypatch.setattr(time_mod, "time", lambda: real_time() - 5)
                await deps.invalidate_user_config("user-1")  # on the replica behind
                monkeypatch.setattr(time_mod, "time", real_time)
                redis.data.pop("user_config:user-1", None)  # hash TTL ran out
                self.app_meta = {"tier": "free", "is_admin": False}
            return res

    gotrue = _SlowGoTrue({"tier": "premium", "is_admin": True})
    monkeypatch.setattr(deps, "_auth_get_user", gotrue)
    _config()  # the in-flight read
    cfg = _config()
    assert cfg.tier == "free" and cfg.is_admin is False
    assert gotrue.calls == 2
    # The version key isn't shortened by cache writes.
    assert redis.ttls["user_config_ver:user-1"] == 86400


@pytest.mark.parametrize("use_redis", [False, True])
def test_read_in_flight_during_invalidation_is_not_stored(monkeypatch, use_redis):
    redis = _FakeRedis()
    if use_redis:
        monkeypatch.setattr("app.core.redis.get_redis", lambda: redis)

    class _SlowGoTrue(_GoTrue):
        async def __call__(self, db, token):
            res = await super().__call__(db, token)
            if self.calls == 1:  # an admin edit lands while this read is in flight
                time.sleep(0.01)
                await deps.invalidate_user_config("user-1")
                self.app_meta = {"tier": "premium"}
            return res

    gotrue = _SlowGoTrue({"tier": "free"})
    monkeypatch.setattr(deps, "_auth_get_user", gotrue)
    assert _config().tier == "free"  # the in-flight answer itself
    assert _config().tier == "premium"  # not served from the stale write
    assert gotrue.calls == 2


def test_redis_errors_ask_gotrue(monkeypatch):
    class _Broken:
        def pipeline(self, *a, **k):
            raise ConnectionError("down")

    monkeypatch.setattr("app.core.redis.get_redis", lambda: _Broken())
    gotrue = _GoTrue()
    monkeypatch.setattr(deps, "_auth_get_user", gotrue)
    assert _config().tier == "premium"
    assert _config().tier == "premium"
    assert gotrue.calls == 2
    assert deps._user_config_cache == {}
    asyncio.run(deps.invalidate_user_config("user-1"))  # never raises


def test_cache_size_is_bounded(monkeypatch):
    monkeypatch.setattr(deps, "_USER_CONFIG_CACHE_MAX", 3)
    for i in range(10):
        asyncio.run(deps._store_auth_fields(f"u{i}", "s", {"tier": "free"}, None, 0))
    assert len(deps._user_config_cache) <= 3


def test_admin_update_invalidates(monkeypatch):
    from app.routers import admin

    dropped: list[str] = []

    async def fake_invalidate(uid):
        dropped.append(uid)

    monkeypatch.setattr(admin, "invalidate_user_config", fake_invalidate)
    user = SimpleNamespace(
        id="user-9", email="a@b.c", app_metadata={"tier": "premium"}, user_metadata={},
        created_at=None, last_sign_in_at=None,
    )
    table = SimpleNamespace(update=lambda *_: SimpleNamespace(eq=lambda *_: SimpleNamespace(execute=lambda: None)))
    admin_db = SimpleNamespace(
        auth=SimpleNamespace(admin=SimpleNamespace(update_user_by_id=lambda uid, body: SimpleNamespace(user=user))),
        table=lambda name: table,
    )
    payload = admin.UserConfigUpdate(tier="premium")
    asyncio.run(admin.update_user_config("user-9", payload, _admin={}, admin_db=admin_db))
    asyncio.run(admin.clear_user_config_field("user-9", "gemini_model", _admin={}, admin_db=admin_db))
    assert dropped == ["user-9", "user-9"]


# --- timezone offset --------------------------------------------------------------------------


class _TzDb:
    def __init__(self, offset=-240, row=True):
        self.calls = 0
        self.offset = offset
        self.row = row

    def table(self, name):
        db = self

        class _Q:
            def select(self, *_):
                return self

            def eq(self, *_):
                return self

            def maybe_single(self):
                return self

            def execute(self):
                db.calls += 1
                return SimpleNamespace(data={"timezone_offset_min": db.offset} if db.row else None)

        return _Q()


def test_tz_cache_hit():
    db = _TzDb(-240)
    assert time_utils.fetch_athlete_timezone_offset_min(db, "a1") == -240
    assert time_utils.fetch_athlete_timezone_offset_min(db, "a1") == -240
    time_utils.athlete_local_date(db, "a1")
    assert db.calls == 1


def test_tz_cache_works_from_worker_threads():
    db = _TzDb(60)

    async def go():
        return await asyncio.gather(
            *[asyncio.to_thread(time_utils.fetch_athlete_timezone_offset_min, db, "a1") for _ in range(5)]
        )

    assert asyncio.run(go()) == [60] * 5
    assert time_utils.fetch_athlete_timezone_offset_min(db, "a1") == 60
    assert db.calls <= 5


def test_tz_cache_expires():
    db = _TzDb(60)
    time_utils.fetch_athlete_timezone_offset_min(db, "a1")
    off, _ = time_utils._tz_cache["a1"]
    time_utils._tz_cache["a1"] = (off, time.monotonic() - 1)
    db.offset = 120
    assert time_utils.fetch_athlete_timezone_offset_min(db, "a1") == 120
    assert db.calls == 2


def test_tz_missing_row_and_errors_not_cached():
    db = _TzDb(row=False)
    assert time_utils.fetch_athlete_timezone_offset_min(db, "a1") == 0
    assert "a1" not in time_utils._tz_cache

    class _Boom:
        def table(self, name):
            raise RuntimeError("db down")

    assert time_utils.fetch_athlete_timezone_offset_min(_Boom(), "a2") == 0
    assert "a2" not in time_utils._tz_cache


def test_tz_invalidated_by_profile_cache_invalidation(monkeypatch):
    monkeypatch.setattr(cache_invalidation, "get_redis", lambda: None)
    db = _TzDb(-240)
    time_utils.fetch_athlete_timezone_offset_min(db, "a1")
    db.offset = 330
    asyncio.run(cache_invalidation.invalidate_athlete_caches("a1"))  # not a profile change
    assert time_utils.fetch_athlete_timezone_offset_min(db, "a1") == -240
    asyncio.run(cache_invalidation.invalidate_athlete_caches("a1", profile=True))
    assert time_utils.fetch_athlete_timezone_offset_min(db, "a1") == 330
    assert db.calls == 2


def test_tz_read_in_flight_during_invalidation_is_not_stored():
    db = _TzDb(-240)
    real_table = db.table

    def table(name):
        q = real_table(name)
        real_execute = q.execute

        def execute():
            res = real_execute()
            asyncio.run(time_utils.invalidate_timezone_offset("a1"))  # profile PATCH lands meanwhile
            db.offset = 330
            return res

        q.execute = execute
        return q

    db.table = table
    assert time_utils.fetch_athlete_timezone_offset_min(db, "a1") == -240
    assert "a1" not in time_utils._tz_cache


def test_tz_ttl_zero_ignores_cached_entries(monkeypatch):
    db = _TzDb(60)
    time_utils.fetch_athlete_timezone_offset_min(db, "a1")
    monkeypatch.setattr(settings, "TIMEZONE_CACHE_TTL_SEC", 0)
    db.offset = 120
    assert time_utils.fetch_athlete_timezone_offset_min(db, "a1") == 120


def test_account_deletion_clears_both_caches(monkeypatch):
    from app.services import account_deletion

    monkeypatch.setattr(deps, "_auth_get_user", _GoTrue())
    _config()
    db = _TzDb(60)
    time_utils.fetch_athlete_timezone_offset_min(db, "a1")
    asyncio.run(account_deletion.clear_account_caches("a1", "user-1"))
    assert "a1" not in time_utils._tz_cache
    assert "user-1" not in deps._user_config_cache


def test_tz_cache_size_is_bounded(monkeypatch):
    monkeypatch.setattr(time_utils, "_TZ_CACHE_MAX", 3)
    db = _TzDb(0)
    for i in range(10):
        time_utils.fetch_athlete_timezone_offset_min(db, f"a{i}")
    assert len(time_utils._tz_cache) <= 3


# --- timezone offset, Redis-backed ------------------------------------------------------------


class _SyncFakeRedis:
    """Blocking client over the same data as a _FakeRedis (one Redis, two clients)."""

    def __init__(self, shared: _FakeRedis):
        self.shared = shared
        self.calls = 0

    def get(self, key):
        self.calls += 1
        v = self.shared.data.get(key)
        return None if v is None else str(v)

    def set(self, key, value, ex=None):
        self.calls += 1
        self.shared.data[key] = value
        self.shared.ttls[key] = ex

    def pipeline(self, transaction=True):
        client = self

        class _Pipe:
            def __init__(self):
                self.ops = []

            def __getattr__(self, name):
                return lambda *a, **k: self.ops.append((name, a, k))

            def execute(self):
                return [getattr(client, name)(*a, **k) for name, a, k in self.ops]

        return _Pipe()


@pytest.fixture
def tz_redis(monkeypatch):
    shared = _FakeRedis()
    sync = _SyncFakeRedis(shared)
    monkeypatch.setattr("app.core.redis.get_redis", lambda: shared)
    monkeypatch.setattr("app.core.redis.get_sync_redis", lambda: sync)
    monkeypatch.setattr(cache_invalidation, "get_redis", lambda: shared)
    return shared, sync


def test_tz_redis_hit_and_no_process_copy(tz_redis):
    shared, _ = tz_redis
    db = _TzDb(-240)
    assert time_utils.fetch_athlete_timezone_offset_min(db, "a1") == -240
    assert time_utils.fetch_athlete_timezone_offset_min(db, "a1") == -240
    assert db.calls == 1
    assert "tz_offset:a1" in shared.data
    assert shared.ttls["tz_offset:a1"] == settings.TIMEZONE_CACHE_TTL_SEC
    assert time_utils._tz_cache == {}  # Redis is the only copy


def test_tz_invalidation_reaches_other_replica(tz_redis):
    db = _TzDb(-240)
    time_utils.fetch_athlete_timezone_offset_min(db, "a1")
    db.offset = 330
    # Profile PATCH on the other replica: shared Redis, not this process.
    asyncio.run(cache_invalidation.invalidate_athlete_caches("a1", profile=True))
    time_utils.clear_timezone_offset_cache()
    assert time_utils.fetch_athlete_timezone_offset_min(db, "a1") == 330
    assert db.calls == 2
    assert tz_redis[0].ttls["tz_offset_ver:a1"] == 86400


def test_tz_redis_blip_reads_db_not_a_stale_copy(tz_redis, monkeypatch):
    shared, sync = tz_redis
    db = _TzDb(-240)
    time_utils.fetch_athlete_timezone_offset_min(db, "a1")
    shared.data["tz_offset_ver:a1"] = 1  # another replica invalidated
    db.offset = 330

    def down(*a, **k):
        raise ConnectionError("redis timeout")

    monkeypatch.setattr(sync, "pipeline", down)
    monkeypatch.setattr(sync, "set", down)
    assert time_utils.fetch_athlete_timezone_offset_min(db, "a1") == 330
    assert db.calls == 2
    assert time_utils._tz_cache == {}


def test_tz_stale_version_not_served(tz_redis):
    shared, _ = tz_redis
    db = _TzDb(-240)
    real_table = db.table

    def table(name):
        q = real_table(name)
        real_execute = q.execute

        def execute():
            res = real_execute()
            if db.calls == 1:  # a profile PATCH lands while this lookup is in flight
                asyncio.run(time_utils.invalidate_timezone_offset("a1"))
                db.offset = 330
            return res

        q.execute = execute
        return q

    db.table = table
    assert time_utils.fetch_athlete_timezone_offset_min(db, "a1") == -240  # the in-flight answer
    assert time_utils.fetch_athlete_timezone_offset_min(db, "a1") == 330  # not the stale write
    assert db.calls == 2


def test_tz_redis_ttl_zero_disables(tz_redis, monkeypatch):
    _, sync = tz_redis
    monkeypatch.setattr(settings, "TIMEZONE_CACHE_TTL_SEC", 0)
    db = _TzDb(60)
    time_utils.fetch_athlete_timezone_offset_min(db, "a1")
    time_utils.fetch_athlete_timezone_offset_min(db, "a1")
    assert db.calls == 2
    assert sync.calls == 0
