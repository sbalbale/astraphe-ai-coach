"""backend/scripts/reencrypt_tokens.py and OAUTH_TOKEN_REJECT_PLAINTEXT."""
from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet, InvalidToken

from app.config import settings
from app.services import token_crypto

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "reencrypt_tokens.py"
_spec = importlib.util.spec_from_file_location("reencrypt_tokens_script", _SCRIPT)
script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)


def _like_to_regex(pattern: str) -> re.Pattern:
    """PostgREST like: * is the wildcard; SQL LIKE: \\ escapes, % and _ are wildcards."""
    out, i = [], 0
    while i < len(pattern):
        c = pattern[i]
        if c == "\\" and i + 1 < len(pattern):
            out.append(re.escape(pattern[i + 1]))
            i += 2
            continue
        out.append({"*": ".*", "%": ".*", "_": "."}.get(c, re.escape(c)))
        i += 1
    return re.compile("".join(out), re.S)


class _FakeTable:
    """Just enough of the supabase query builder for the script: select with gt/order/limit
    and update with eq/like filters, against an in-memory list of rows."""

    def __init__(self, db: "_FakeDB"):
        self.db = db
        self._op = None
        self._payload = None
        self._filters: list = []
        self._limit = None

    def select(self, _cols):
        self._op = "select"
        return self

    def order(self, _col):
        return self

    def limit(self, n):
        self._limit = n
        return self

    def gt(self, col, val):
        self._filters.append(lambda r, c=col, v=val: r.get(c) > v)
        return self

    def like(self, col, pattern):
        self.db.likes += 1
        rx = _like_to_regex(pattern)
        self._filters.append(lambda r, c=col: isinstance(r.get(c), str) and rx.fullmatch(r[c]) is not None)
        return self

    def update(self, payload):
        self._op = "update"
        self._payload = payload
        return self

    def eq(self, col, val):
        self._filters.append(lambda r, c=col, v=val: r.get(c) == v)
        return self

    def execute(self):
        if self._op == "select":
            rows = sorted((r for r in self.db.rows if all(f(r) for f in self._filters)), key=lambda r: r["id"])
            return SimpleNamespace(data=[dict(r) for r in rows[: self._limit]])
        if self.db.before_update:
            self.db.before_update(self.db)
        if self.db.fail_ids and any(f({"id": i}) for i in self.db.fail_ids for f in self._filters[:1]):
            raise RuntimeError("414 Request-URI Too Large")
        matched = [r for r in self.db.rows if all(f(r) for f in self._filters)]
        for r in matched:
            r.update(self._payload)
        self.db.updates += len(matched)
        return SimpleNamespace(data=[dict(r) for r in matched])


class _FakeDB:
    def __init__(self, rows):
        self.rows = rows
        self.updates = 0
        self.likes = 0
        self.before_update = None
        self.fail_ids: set[str] = set()

    def table(self, name):
        assert name == "oauth_tokens"
        return _FakeTable(self)


@pytest.fixture
def keys(monkeypatch):
    old, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    monkeypatch.setattr(settings, "OAUTH_TOKEN_ENCRYPTION_KEY", new)
    monkeypatch.setattr(settings, "OAUTH_TOKEN_ENCRYPTION_KEYS_OLD", old)
    monkeypatch.setattr(settings, "OAUTH_TOKEN_REJECT_PLAINTEXT", False)
    token_crypto._fernet.cache_clear()
    yield Fernet(old.encode()), Fernet(new.encode())
    token_crypto._fernet.cache_clear()


def _enc(f: Fernet, s: str) -> str:
    return f.encrypt(s.encode()).decode()


def _rows(old: Fernet, new: Fernet, stranger: Fernet):
    return [
        {"id": "1", "provider": "whoop", "access_token": "plain-a", "refresh_token": "plain-r"},
        {"id": "2", "provider": "strava", "access_token": _enc(old, "old-a"), "refresh_token": _enc(new, "new-r")},
        {"id": "3", "provider": "intervals_icu", "access_token": _enc(new, "new-a"), "refresh_token": None},
        {"id": "4", "provider": "garmin", "access_token": _enc(stranger, "lost"), "refresh_token": ""},
    ]


def test_apply_encrypts_plaintext_and_moves_old_keys_and_is_idempotent(keys):
    old, new = keys
    stranger = Fernet(Fernet.generate_key())
    db = _FakeDB(_rows(old, new, stranger))
    lost_blob = db.rows[3]["access_token"]
    current_blob = db.rows[2]["access_token"]

    counts = script.run(db, apply=True, log=lambda _m: None)

    assert counts["access_token:plaintext"] == 1
    assert counts["refresh_token:plaintext"] == 1
    assert counts["access_token:old_key"] == 1
    assert counts["access_token:undecryptable"] == 1
    assert counts["rows_updated"] == 2
    by_id = {r["id"]: r for r in db.rows}
    # Everything that was readable now decrypts with the primary key alone.
    assert new.decrypt(by_id["1"]["access_token"].encode()) == b"plain-a"
    assert new.decrypt(by_id["1"]["refresh_token"].encode()) == b"plain-r"
    assert new.decrypt(by_id["2"]["access_token"].encode()) == b"old-a"
    assert new.decrypt(by_id["2"]["refresh_token"].encode()) == b"new-r"
    # Already-current and undecryptable values are not touched.
    assert by_id["3"]["access_token"] == current_blob
    assert by_id["4"]["access_token"] == lost_blob
    assert by_id["4"]["refresh_token"] == ""

    # Second run: nothing to do.
    db.updates = 0
    again = script.run(db, apply=True, log=lambda _m: None)
    assert db.updates == 0
    # Only the undecryptable value is left, and --check counts it.
    assert script.needs_work(again) == 1


def test_dry_run_writes_nothing(keys):
    old, new = keys
    db = _FakeDB(_rows(old, new, Fernet(Fernet.generate_key())))
    before = [dict(r) for r in db.rows]
    counts = script.run(db, apply=False, log=lambda _m: None)
    assert db.rows == before
    assert db.updates == 0
    assert script.needs_work(counts) == 4  # 2 plaintext + 1 old key + 1 undecryptable


def test_concurrent_refresh_is_not_overwritten(keys):
    old, new = keys
    db = _FakeDB([{"id": "1", "provider": "whoop", "access_token": "plain-a", "refresh_token": None}])
    fresh = _enc(new, "refreshed-by-api")

    def api_refreshes(d):
        d.rows[0]["access_token"] = fresh
        d.before_update = None

    db.before_update = api_refreshes
    counts = script.run(db, apply=True, log=lambda _m: None)
    assert counts["rows_skipped_changed"] == 1
    assert db.rows[0]["access_token"] == fresh


def test_paginates_past_one_page(keys, monkeypatch):
    _old, new = keys
    monkeypatch.setattr(script, "PAGE_SIZE", 2)
    db = _FakeDB([{"id": f"{i:02d}", "provider": "whoop", "access_token": f"p{i}", "refresh_token": None} for i in range(5)])
    counts = script.run(db, apply=True, log=lambda _m: None)
    assert counts["rows_updated"] == 5
    assert all(new.decrypt(r["access_token"].encode()) for r in db.rows)


def test_refuses_without_key(monkeypatch):
    monkeypatch.setattr(settings, "OAUTH_TOKEN_ENCRYPTION_KEY", None)
    token_crypto._fernet.cache_clear()
    with pytest.raises(SystemExit):
        script.run(_FakeDB([]), apply=True)
    token_crypto._fernet.cache_clear()


def test_main_check_exit_codes(keys, monkeypatch):
    old, new = keys
    db = _FakeDB([{"id": "1", "provider": "whoop", "access_token": "plain", "refresh_token": None}])
    import app.dependencies as deps

    monkeypatch.setattr(deps, "get_admin_db", lambda: db)
    assert script.main(["--check"]) == 1
    assert script.main(["--apply"]) == 0
    assert script.main(["--check"]) == 0


# --- OAUTH_TOKEN_REJECT_PLAINTEXT ----------------------------------------------------


def test_plaintext_accepted_by_default(keys):
    assert token_crypto.decrypt_token("legacy-plain") == "legacy-plain"
    assert token_crypto.decrypt_oauth_row({"access_token": "legacy-plain"})["access_token"] == "legacy-plain"


def test_plaintext_rejected_when_flag_on(keys, monkeypatch):
    old, new = keys
    monkeypatch.setattr(settings, "OAUTH_TOKEN_REJECT_PLAINTEXT", True)
    with pytest.raises(InvalidToken):
        token_crypto.decrypt_token("legacy-plain")
    row = token_crypto.decrypt_oauth_row({"access_token": "legacy-plain", "refresh_token": _enc(old, "r")})
    assert row["access_token"] is None  # reads as "not connected"
    assert row["refresh_token"] == "r"  # encrypted values (any configured key) still work


def test_flag_has_no_effect_without_key(monkeypatch):
    monkeypatch.setattr(settings, "OAUTH_TOKEN_ENCRYPTION_KEY", None)
    monkeypatch.setattr(settings, "OAUTH_TOKEN_REJECT_PLAINTEXT", True)
    token_crypto._fernet.cache_clear()
    assert token_crypto.decrypt_token("plain") == "plain"
    token_crypto._fernet.cache_clear()


def test_primary_fernet_ignores_old_keys(keys):
    old, new = keys
    primary = token_crypto.primary_fernet()
    with pytest.raises(InvalidToken):
        primary.decrypt(_enc(old, "x").encode())
    assert primary.decrypt(_enc(new, "x").encode()) == b"x"


def test_long_values_use_prefix_compare_and_set(keys):
    old, new = keys
    long_plain = "x_%\\" + "y" * 3000  # LIKE metacharacters at the start, then long
    long_old = _enc(old, "s" * 3000)
    db = _FakeDB([{"id": "1", "provider": "garmin", "access_token": long_plain, "refresh_token": long_old}])
    counts = script.run(db, apply=True, log=lambda _m: None)
    assert counts["rows_updated"] == 1
    assert db.likes == 2
    assert new.decrypt(db.rows[0]["access_token"].encode()).decode() == long_plain
    assert new.decrypt(db.rows[0]["refresh_token"].encode()).decode() == "s" * 3000


def test_prefix_compare_and_set_still_detects_a_refresh(keys):
    _old, new = keys
    long_plain = "p" * 2000
    db = _FakeDB([{"id": "1", "provider": "garmin", "access_token": long_plain, "refresh_token": None}])
    fresh = _enc(new, "q" * 2000)

    def api_refreshes(d):
        d.rows[0]["access_token"] = fresh
        d.before_update = None

    db.before_update = api_refreshes
    counts = script.run(db, apply=True, log=lambda _m: None)
    assert counts["rows_skipped_changed"] == 1
    assert db.rows[0]["access_token"] == fresh


def test_failed_write_is_reported_and_the_run_continues(keys):
    db = _FakeDB(
        [
            {"id": "1", "provider": "garmin", "access_token": "plain-1", "refresh_token": None},
            {"id": "2", "provider": "whoop", "access_token": "plain-2", "refresh_token": None},
        ]
    )
    db.fail_ids = {"1"}
    logs: list[str] = []
    counts = script.run(db, apply=True, log=logs.append)
    assert counts["rows_failed"] == 1
    assert counts["rows_updated"] == 1
    assert db.rows[0]["access_token"] == "plain-1"
    assert token_crypto.is_encrypted(db.rows[1]["access_token"])
    assert not any("plain-1" in line for line in logs)  # values never logged


def test_rows_deleted_mid_scan_do_not_hide_later_rows(keys, monkeypatch):
    monkeypatch.setattr(script, "PAGE_SIZE", 2)
    db = _FakeDB([{"id": f"{i:02d}", "provider": "whoop", "access_token": f"p{i}", "refresh_token": None} for i in range(5)])
    real_table = db.table
    state = {"selects": 0}

    def table(name):
        t = real_table(name)
        orig_execute = t.execute

        def execute():
            if t._op == "select":
                state["selects"] += 1
                if state["selects"] == 2:  # a user disconnects after page 1 was read
                    db.rows[:] = [r for r in db.rows if r["id"] != "00"]
            return orig_execute()

        t.execute = execute
        return t

    db.table = table
    counts = script.run(db, apply=False, log=lambda _m: None)
    assert counts["access_token:plaintext"] == 5  # every row seen once
