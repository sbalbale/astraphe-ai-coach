import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.services import account_deletion


class _Client:
    calls: list = []

    def __init__(self, *_a, **_k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False

    async def post(self, url, data=None):
        _Client.calls.append(("post", url, data))
        return SimpleNamespace(status_code=200)

    async def delete(self, url, headers=None):
        _Client.calls.append(("delete", url, headers))
        return SimpleNamespace(status_code=204)


def test_revokes_strava_and_whoop():
    _Client.calls = []
    db = MagicMock()
    db.table.return_value.select.return_value.eq.return_value.in_.return_value.execute.return_value = SimpleNamespace(
        data=[{"provider": "strava", "access_token": "s"}, {"provider": "whoop", "access_token": "w"}]
    )
    with patch.object(account_deletion.httpx, "AsyncClient", _Client), patch.object(
        account_deletion, "decrypt_oauth_row", lambda r: r
    ):
        out = asyncio.run(account_deletion.revoke_provider_grants(db, "a1"))
    assert out == {"strava": True, "whoop": True}
    assert _Client.calls[0] == ("post", account_deletion.STRAVA_DEAUTHORIZE_URL, {"access_token": "s"})
    assert _Client.calls[1][0] == "delete" and _Client.calls[1][1].endswith("/user/access")


def test_token_read_failure_returns_empty():
    db = MagicMock()
    db.table.side_effect = RuntimeError("db down")
    assert asyncio.run(account_deletion.revoke_provider_grants(db, "a1")) == {}


# --- storage and caches --------------------------------------------------------------------

class _Bucket:
    """Storage lists one folder level at a time; folders have id None."""

    def __init__(self, tree: dict[str, list[dict]]):
        self.tree, self.removed, self.listed = tree, [], []

    def list(self, path, options=None):
        self.listed.append(path)
        return self.tree.get(path, [])

    def remove(self, paths):
        self.removed.extend(paths)
        return [{"name": p} for p in paths]


def test_deletes_streams_and_chat_uploads_for_the_account():
    streams = _Bucket({"ath-1": [{"name": "w1.json.gz", "id": "o1"}, {"name": "w2.json.gz", "id": "o2"}]})
    uploads = _Bucket(
        {
            "coach/user-1": [{"name": "conv-a", "id": None}, {"name": "conv-b", "id": None}],
            "coach/user-1/conv-a": [{"name": "1.jpg", "id": "f1"}],
            "coach/user-1/conv-b": [{"name": "2.png", "id": "f2"}, {"name": "3.png", "id": "f3"}],
        }
    )
    exports = _Bucket({"user-1": [{"name": "job-1.zip", "id": "z1"}]})
    db = MagicMock()
    db.storage.from_.side_effect = lambda b: {"activity-streams": streams, "coach-uploads": uploads, "account-exports": exports}[b]
    out = account_deletion.delete_storage_objects(db, "ath-1", "user-1")
    assert out == {"activity-streams": 2, "coach-uploads": 3, "account-exports": 1}
    assert exports.removed == ["user-1/job-1.zip"]
    assert streams.removed == ["ath-1/w1.json.gz", "ath-1/w2.json.gz"]
    assert sorted(uploads.removed) == ["coach/user-1/conv-a/1.jpg", "coach/user-1/conv-b/2.png", "coach/user-1/conv-b/3.png"]
    # Only the account's own folders are listed.
    assert all(p.startswith("ath-1") for p in streams.listed)
    assert all(p.startswith("coach/user-1") for p in uploads.listed)


def test_storage_pages_and_chunks(monkeypatch):
    monkeypatch.setattr(account_deletion, "_LIST_PAGE", 2)
    monkeypatch.setattr(account_deletion, "_REMOVE_CHUNK", 2)
    files = [{"name": f"w{i}.json.gz", "id": f"o{i}"} for i in range(5)]

    class Paged(_Bucket):
        def __init__(self):
            super().__init__({})
            self.chunks = []

        def list(self, path, options=None):
            o = (options or {}).get("offset", 0)
            return files[o : o + options["limit"]] if path == "ath-1" else []

        def remove(self, paths):
            self.chunks.append(list(paths))

    b = Paged()
    db = MagicMock()
    db.storage.from_.return_value = b
    out = account_deletion.delete_storage_objects(db, "ath-1", "user-1")
    assert out["activity-streams"] == 5
    assert [len(c) for c in b.chunks] == [2, 2, 1]


def test_storage_never_lists_a_bucket_root():
    db = MagicMock()
    assert account_deletion.delete_storage_objects(db, "", "") == {}
    db.storage.from_.assert_not_called()


def test_storage_failure_is_reported_not_raised():
    db = MagicMock()
    db.storage.from_.side_effect = RuntimeError("storage down")
    assert account_deletion.delete_storage_objects(db, "ath-1", "user-1") == {
        "activity-streams": -1, "coach-uploads": -1, "account-exports": -1,
    }


class _Redis:
    def __init__(self, keys):
        self.keys, self.deleted = set(keys), []

    async def scan_iter(self, match=None, count=None):
        import fnmatch

        for k in list(self.keys):
            if fnmatch.fnmatchcase(k, match):
                yield k

    async def delete(self, *keys):
        self.deleted.extend(keys)
        n = len(self.keys & set(keys))
        self.keys -= set(keys)
        return n


def test_clears_every_cached_key_for_the_athlete():
    from app import dependencies

    r = _Redis(
        [
            "state:ath-1", "profile:ath-1", "zones:ath-1", "zones_version:ath-1", "body_version:ath-1",
            "body:ath-1:v3:weight", "detail:ath-1:v2:w1", "zones:workout:ath-1:v2:w1", "streams:ath-1:w1",
            "coach:progress:ath-1:c1", "plan_imports:ath-1:2026-12-07", "rl:ath-1:ai:minute",
            "state:ath-2", "rl:ath-2:ai:minute",
        ]
    )
    dependencies._athlete_ids["user-1"] = ("ath-1", 1e12)
    dependencies._trial_expiry_written.add("user-1")
    with patch("app.core.redis.get_redis", return_value=r), patch("app.services.ai_coach.invalidate_context_cache") as ctx:
        n = asyncio.run(account_deletion.clear_account_caches("ath-1", "user-1"))
    assert n == 12
    assert r.keys == {"state:ath-2", "rl:ath-2:ai:minute"}
    assert "user-1" not in dependencies._athlete_ids and "user-1" not in dependencies._trial_expiry_written
    ctx.assert_called_once_with("ath-1")


def test_cache_cleanup_without_redis_or_on_failure():
    with patch("app.core.redis.get_redis", return_value=None):
        assert asyncio.run(account_deletion.clear_account_caches("ath-1", "user-1")) == 0

    class Broken:
        def scan_iter(self, **_k):
            raise RuntimeError("redis down")

    with patch("app.core.redis.get_redis", return_value=Broken()):
        assert asyncio.run(account_deletion.clear_account_caches("ath-1", "user-1")) == 0


def test_other_replicas_drop_a_deleted_users_athlete_id_quickly(monkeypatch):
    """The user -> athlete cache is per process; a replica that didn't serve the delete
    must find the row gone within a short TTL, not keep serving it (audit Info)."""
    import time

    import pytest
    from fastapi import HTTPException

    from app import dependencies

    assert dependencies._ATHLETE_ID_TTL_SEC <= 60
    rows = [[{"id": "ath-1"}]]

    async def fake_call(fn, *args, timeout=None):
        return SimpleNamespace(data=rows[0])

    monkeypatch.setattr(dependencies, "_run_supabase_call", fake_call)
    assert asyncio.run(dependencies._fetch_athlete_id_for_user(object(), "user-1")) == "ath-1"
    _, expires = dependencies._athlete_ids["user-1"]
    assert expires <= time.monotonic() + dependencies._ATHLETE_ID_TTL_SEC
    rows[0] = []  # deleted by the other replica
    assert asyncio.run(dependencies._fetch_athlete_id_for_user(object(), "user-1")) == "ath-1"  # still cached
    dependencies._athlete_ids["user-1"] = ("ath-1", time.monotonic() - 1)  # TTL elapsed
    with pytest.raises(HTTPException) as e:
        asyncio.run(dependencies._fetch_athlete_id_for_user(object(), "user-1"))
    assert e.value.status_code == 404
