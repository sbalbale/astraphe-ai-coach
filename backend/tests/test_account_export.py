"""User rights (compliance U5): GET /v1/account/export, free-tier read/delete of coach
chats and memories, conversation photo cleanup, and deleting a day of biometrics."""

from __future__ import annotations

import io
import json
import os
import re
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.dependencies import (
    REAUTH_REQUIRED_DETAIL,
    UserConfig,
    get_admin_db,
    get_current_athlete,
    get_recently_authenticated_user,
    get_user_config,
    get_user_db,
)
from app.main import app
from app.services import account_export as export_service

ATHLETE = "550e8400-e29b-41d4-a716-446655440000"
USER = "11111111-2222-3333-4444-555555555555"
CONV = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
MIGRATIONS = Path(__file__).resolve().parents[2] / "supabase" / "migrations"


# ---------------------------------------------------------------------------
# A small in-memory Supabase stand-in: tables of dict rows plus storage buckets.
# ---------------------------------------------------------------------------


class _Q:
    def __init__(self, db: "_Db", table: str):
        self.db, self.table = db, table
        self.filters: list[tuple[str, object]] = []
        self.op = "select"
        self.cols = "*"
        self.rng: tuple[int, int] | None = None
        self.payload = None
        self.single = False

    def select(self, cols="*", **_k):
        self.cols = cols
        return self

    def eq(self, col, val):
        self.filters.append((col, val))
        return self

    def order(self, *_a, **_k):
        return self

    def limit(self, *_a, **_k):
        return self

    def range(self, a, b):
        self.rng = (a, b)
        return self

    def maybe_single(self):
        self.single = True
        return self

    def delete(self):
        self.op = "delete"
        return self

    def insert(self, payload):
        self.op, self.payload = "insert", payload
        return self

    def in_(self, col, vals):
        self.filters.append((col, ("in", tuple(vals))))
        return self

    def lt(self, col, val):
        self.filters.append((col, ("lt", val)))
        return self

    @property
    def not_(self):
        self._negate = True
        return self

    def is_(self, col, val):
        assert val == "null"
        self.filters.append((col, ("isnot" if getattr(self, "_negate", False) else "is", None)))
        self._negate = False
        return self

    def update(self, payload):
        self.op, self.payload = "update", payload
        return self

    @staticmethod
    def _ok(have, want):
        if isinstance(want, tuple) and len(want) == 2 and want[0] in ("in", "lt", "is", "isnot"):
            if want[0] == "in":
                return have in want[1]
            if want[0] in ("is", "isnot"):
                return (have is None) == (want[0] == "is")
            return have is not None and str(have) < str(want[1])
        return have == want

    def _match(self, row):
        return all(self._ok(row.get(c), v) for c, v in self.filters)

    def execute(self):
        self.db.calls.append((self.table, self.op, list(self.filters)))
        if self.table in self.db.fail:
            raise RuntimeError("db down")
        rows = self.db.tables.setdefault(self.table, [])
        if self.op == "insert":
            row = dict(self.payload)
            row.setdefault("id", f"{self.table}-{len(rows) + 1}")
            rows.append(row)
            return SimpleNamespace(data=[dict(row)])
        hit = [r for r in rows if self._match(r)]
        if self.op == "delete":
            self.db.tables[self.table] = [r for r in rows if not self._match(r)]
            return SimpleNamespace(data=hit)
        if self.op == "update":
            for r in hit:
                r.update(self.payload)
            return SimpleNamespace(data=[dict(r) for r in hit])
        if self.cols != "*":
            keep = [c.strip().split("(")[0] for c in self.cols.split(",")]  # embeds: coach_messages(count)
            hit = [{k: r.get(k) for k in keep if k in r} for r in hit]
        else:
            hit = [dict(r) for r in hit]
        if self.rng:
            hit = hit[self.rng[0] : self.rng[1] + 1]
        if self.single:
            return SimpleNamespace(data=hit[0] if hit else None)
        return SimpleNamespace(data=hit)


class _Bucket:
    def __init__(self, files: dict[str, bytes]):
        self.files = files
        self.removed: list[str] = []

    def list(self, prefix, _opts=None):
        seen, out = set(), []
        for path, data in self.files.items():
            if not path.startswith(prefix + "/"):
                continue
            rest = path[len(prefix) + 1 :]
            head = rest.split("/", 1)[0]
            if head in seen:
                continue
            seen.add(head)
            if "/" in rest:
                out.append({"name": head, "id": None})
            else:
                out.append({"name": head, "id": "obj", "metadata": {"size": len(data)}})
        return out

    def download(self, path):
        return self.files[path]

    def remove(self, paths):
        for p in paths:
            self.removed.append(p)
            self.files.pop(p, None)


class _Storage:
    def __init__(self, buckets):
        self.buckets = buckets

    def from_(self, bucket_id):
        return self.buckets.setdefault(bucket_id, _Bucket({}))


class _Db:
    def __init__(self, tables=None, buckets=None, fail=()):
        self.tables = tables or {}
        self.storage = _Storage(buckets or {})
        self.calls: list = []
        self.fail = set(fail)

    def table(self, name):
        return _Q(self, name)


def _auth_user(uid=USER):
    return SimpleNamespace(
        id=uid, email="runner@example.com", phone="", created_at="2026-01-01T00:00:00Z",
        email_confirmed_at=None, last_sign_in_at="2026-12-31T10:00:00Z",
        app_metadata={"tier": "free", "is_admin": False}, user_metadata={"name": "R"},
    )


def _seed_db():
    other = "99999999-9999-9999-9999-999999999999"
    return _Db(
        tables={
            "athletes": [
                {"id": ATHLETE, "user_id": USER, "display_name": "R", "privacy_settings": {"marketing": True}},
                {"id": other, "user_id": "someone-else", "display_name": "X"},
            ],
            "workouts": [{"id": f"w{i}", "athlete_id": ATHLETE, "sport": "run"} for i in range(3)]
            + [{"id": "wx", "athlete_id": other}],
            "coach_memories": [
                {"id": "m1", "athlete_id": ATHLETE, "content": "Left knee surgery 2024",
                 "memory_type": "note", "embedding": [0.1] * 8},
            ],
            "oauth_tokens": [
                {"id": "t1", "athlete_id": ATHLETE, "provider": "whoop", "external_user_id": "42",
                 "access_token": "SECRET-ACCESS", "refresh_token": "SECRET-REFRESH"},
            ],
            "push_tokens": [{"id": "p1", "athlete_id": ATHLETE, "token": "abcdefghijklmnop12345678"}],
            "athlete_consents": [{"id": "c1", "athlete_id": ATHLETE, "kind": "terms", "version": "2026-12"}],
            "coach_message_reports": [{"id": "r1", "athlete_id": ATHLETE, "reason": "inaccurate"}],
            "premium_requests": [{"id": "pr1", "user_id": USER, "athlete_id": ATHLETE}],
            "biometrics": [{"id": "b1", "athlete_id": ATHLETE, "date": "2026-12-30", "hrv": 55}],
        },
        buckets={
            "activity-streams": _Bucket({f"{ATHLETE}/w0.json.gz": b"\x1f\x8bstream"}),
            "coach-uploads": _Bucket({
                f"coach/{USER}/{CONV}/photo.jpg": b"jpegdata",
                f"coach/someone-else/{CONV}/x.jpg": b"not mine",
            }),
        },
    )


def _read_zip(path_or_bytes) -> zipfile.ZipFile:
    if isinstance(path_or_bytes, (bytes, bytearray)):
        return zipfile.ZipFile(io.BytesIO(path_or_bytes))
    return zipfile.ZipFile(path_or_bytes)


# ---------------------------------------------------------------------------
# Every athlete table is in the export
# ---------------------------------------------------------------------------


def _athlete_scoped_tables() -> set[str]:
    """public tables whose CREATE TABLE has an athlete_id or user_id column."""
    out = set()
    pat = re.compile(
        r"create\s+table\s+(?:if\s+not\s+exists\s+)?(?:public\.)?([a-z_]+)\s*\((.*?)\n\s*\)\s*;",
        re.IGNORECASE | re.DOTALL,
    )
    for f in sorted(MIGRATIONS.glob("*.sql")):
        for name, body in pat.findall(f.read_text()):
            if re.search(r"^\s*(athlete_id|user_id)\s", body, re.IGNORECASE | re.MULTILINE):
                out.add(name.lower())
    return out


def test_every_athlete_table_is_exported():
    scoped = _athlete_scoped_tables()
    assert {"workouts", "coach_memories", "athlete_consents", "coach_message_reports"} <= scoped
    missing = scoped - set(export_service.EXPORTED_TABLES) - set(export_service.EXCLUDED_TABLES)
    assert not missing, f"add these tables to account_export._TABLES: {sorted(missing)}"


# ---------------------------------------------------------------------------
# write_export
# ---------------------------------------------------------------------------


class _NoSeek:
    """A write-only stream, like the HTTP response the router writes to."""

    def __init__(self):
        self.buf = bytearray()

    def write(self, b):
        self.buf += b
        return len(b)

    def flush(self):
        pass


def _export(db, **kw):
    out = _NoSeek()
    manifest = export_service.write_export(out, db, ATHLETE, _auth_user(), **kw)
    return _read_zip(bytes(out.buf)), manifest


def test_export_contents():
    zf, _manifest = _export(_seed_db())
    names = set(zf.namelist())
    for t in export_service.EXPORTED_TABLES:
        assert f"data/{t}.json" in names
    assert {"README.txt", "manifest.json", "account.json", "recipients.json"} <= names
    assert zf.namelist()[-1] == "manifest.json"

    workouts = json.loads(zf.read("data/workouts.json"))
    assert [w["id"] for w in workouts] == ["w0", "w1", "w2"]  # not the other athlete's

    athletes = json.loads(zf.read("data/athletes.json"))
    assert [a["id"] for a in athletes] == [ATHLETE]

    mem = json.loads(zf.read("data/coach_memories.json"))
    assert mem[0]["content"] == "Left knee surgery 2024" and "embedding" not in mem[0]

    tok = json.loads(zf.read("data/oauth_tokens.json"))
    assert tok[0]["provider"] == "whoop"
    blob = b"".join(zf.read(n) for n in names)
    assert b"SECRET-ACCESS" not in blob and b"SECRET-REFRESH" not in blob

    push = json.loads(zf.read("data/push_tokens.json"))
    assert push[0]["token"] == "…12345678"

    assert json.loads(zf.read("data/premium_requests.json"))[0]["id"] == "pr1"
    assert json.loads(zf.read("data/athlete_consents.json"))[0]["kind"] == "terms"

    assert zf.read(f"files/activity-streams/{ATHLETE}/w0.json.gz") == b"\x1f\x8bstream"
    assert zf.read(f"files/coach-uploads/coach/{USER}/{CONV}/photo.jpg") == b"jpegdata"
    assert not any("someone-else" in n for n in names)

    account = json.loads(zf.read("account.json"))
    assert account["email"] == "runner@example.com"
    assert account["plan"] == {"tier": "free"}  # no is_admin or other internals

    rec = {r["name"]: r for r in json.loads(zf.read("recipients.json"))["recipients"]}
    assert rec["WHOOP, Inc."]["applies"] is True
    assert rec["Garmin Ltd."]["applies"] is False
    assert rec["Google Firebase Cloud Messaging"]["applies"] is True
    assert "marketing" in rec["Resend (Resend, Inc.)"]["data"]

    manifest = json.loads(zf.read("manifest.json"))
    assert manifest["tables"]["workouts"] == 3
    assert manifest["files"] == {"activity-streams": 1, "coach-uploads": 1}
    assert manifest["omitted"] == []


def test_export_paginates():
    db = _Db(tables={"workouts": [{"id": f"w{i:03d}", "athlete_id": ATHLETE} for i in range(1203)]})
    zf, _m = _export(db)
    rows = json.loads(zf.read("data/workouts.json"))
    assert len(rows) == 1203 and len({r["id"] for r in rows}) == 1203


def test_export_size_cap_lists_files_it_leaves_out():
    db = _seed_db()
    db.storage.buckets["coach-uploads"].files[f"coach/{USER}/{CONV}/big.jpg"] = b"x" * 5000
    zf, manifest = _export(db, max_bytes=3000)
    assert any(o["path"].endswith("big.jpg") for o in manifest["omitted"])
    assert f"files/coach-uploads/coach/{USER}/{CONV}/big.jpg" not in zf.namelist()
    assert f"files/coach-uploads/coach/{USER}/{CONV}/photo.jpg" in zf.namelist()


def test_unreadable_table_is_listed_and_the_rest_still_exported(monkeypatch):
    monkeypatch.setattr(export_service, "_RETRY_PAUSE_SECONDS", 0)
    db = _seed_db()
    db.fail.add("workouts")
    zf, manifest = _export(db)
    assert json.loads(zf.read("data/workouts.json")) == []  # still valid JSON
    assert manifest["omitted"] == [
        {"table": "workouts", "rows_included": 0, "reason": "couldn't be read completely; try again later"}
    ]
    assert json.loads(zf.read("data/coach_memories.json"))[0]["content"] == "Left knee surgery 2024"


def test_failed_export_has_no_central_directory(monkeypatch):
    def _boom(*_a, **_k):
        raise RuntimeError("storage exploded")

    monkeypatch.setattr(export_service, "_recipient_facts", _boom)
    out = _NoSeek()
    with pytest.raises(RuntimeError):
        export_service.write_export(out, _seed_db(), ATHLETE, _auth_user())
    assert len(out.buf) > 0
    with pytest.raises(zipfile.BadZipFile):
        zipfile.ZipFile(io.BytesIO(bytes(out.buf)))


def test_export_storage_failure_is_listed_not_fatal():
    db = _seed_db()

    class _Broken:
        def from_(self, _b):
            raise RuntimeError("storage down")

    db.storage = _Broken()
    _zf, manifest = _export(db)
    assert {o["bucket"] for o in manifest["omitted"]} == {"activity-streams", "coach-uploads"}


# ---------------------------------------------------------------------------
# GET /v1/account/export
# ---------------------------------------------------------------------------


@pytest.fixture
def export_client():
    db = _seed_db()
    app.dependency_overrides[get_current_athlete] = lambda: ATHLETE
    app.dependency_overrides[get_recently_authenticated_user] = lambda: _auth_user()
    app.dependency_overrides[get_user_db] = lambda: db
    app.dependency_overrides[get_admin_db] = lambda: db
    with TestClient(app) as c:
        yield c, db
    app.dependency_overrides = {}


def test_export_endpoint_streams_zip(export_client):
    client, _db = export_client
    res = client.get("/v1/account/export")
    assert res.status_code == 200
    assert res.headers["content-type"] == "application/zip"
    assert "attachment" in res.headers["content-disposition"]
    assert res.headers["cache-control"] == "no-store"
    zf = _read_zip(res.content)
    assert "data/coach_memories.json" in zf.namelist()
    assert json.loads(zf.read("manifest.json"))["tables"]["workouts"] == 3


def test_export_streams_large_exports_in_chunks(export_client):
    client, db = export_client
    db.storage.buckets["coach-uploads"].files[f"coach/{USER}/{CONV}/big.jpg"] = os.urandom(300 * 1024)
    with client.stream("GET", "/v1/account/export") as res:
        assert res.status_code == 200
        chunks = list(res.iter_raw())
    zf = _read_zip(b"".join(chunks))
    assert len(zf.read(f"files/coach-uploads/coach/{USER}/{CONV}/big.jpg")) == 300 * 1024


def test_export_failure_is_500_and_does_not_use_up_the_limit(export_client, monkeypatch):
    client, _db = export_client
    real = export_service.write_export

    def _boom(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(export_service, "write_export", _boom)
    for _ in range(3):
        res = client.get("/v1/account/export")
        assert res.status_code == 500
    monkeypatch.setattr(export_service, "write_export", real)
    assert client.get("/v1/account/export").status_code == 200
    assert client.get("/v1/account/export").status_code == 200
    assert client.get("/v1/account/export").status_code == 429


def test_export_rate_limited_twice_a_day(export_client):
    client, _db = export_client
    assert client.get("/v1/account/export").status_code == 200
    assert client.get("/v1/account/export").status_code == 200
    res = client.get("/v1/account/export")
    assert res.status_code == 429
    assert "twice a day" in res.json()["detail"]


def test_export_needs_recent_sign_in(export_client):
    client, _db = export_client

    def _stale():
        raise HTTPException(status_code=401, detail=REAUTH_REQUIRED_DETAIL)

    app.dependency_overrides[get_recently_authenticated_user] = _stale
    for _ in range(3):  # a refused attempt doesn't use up the daily limit
        res = client.get("/v1/account/export")
        assert res.status_code == 401
        assert res.json()["detail"] == REAUTH_REQUIRED_DETAIL
    app.dependency_overrides[get_recently_authenticated_user] = lambda: _auth_user()
    assert client.get("/v1/account/export").status_code == 200


def test_export_refuses_mismatched_user(export_client):
    client, _db = export_client
    app.dependency_overrides[get_recently_authenticated_user] = lambda: _auth_user("someone-else")
    assert client.get("/v1/account/export").status_code == 403


def test_export_not_blocked_by_withdrawn_consent(export_client, monkeypatch):
    from app.services import consents as consent_service
    from app.services.consents import ConsentState

    monkeypatch.setattr(consent_service, "load_consent_state", lambda db, a: ConsentState(date_of_birth=None, active={}))
    client, _db = export_client
    assert client.get("/v1/account/export").status_code == 200


# ---------------------------------------------------------------------------
# Coach: read and delete without Premium; create stays gated
# ---------------------------------------------------------------------------


def _free_config():
    return UserConfig(
        user_id=USER, tier="free", gemini_model="m", gemini_analysis_model="m2",
        rate_limit_rpm=5, rate_limit_rph=20, is_admin=False,
    )


@pytest.fixture
def free_coach_client():
    db = _Db(
        tables={
            "coach_conversations": [{"id": CONV, "athlete_id": ATHLETE, "title": "Old chat", "unread": False}],
            "coach_messages": [
                {"id": "msg1", "athlete_id": ATHLETE, "conversation_id": CONV, "role": "user",
                 "content": "hi", "image_urls": [], "created_at": "2026-12-01T00:00:00Z"},
            ],
            "coach_memories": [{"id": "33333333-3333-3333-3333-333333333333", "athlete_id": ATHLETE, "content": "knee"}],
        },
        buckets={"coach-uploads": _Bucket({
            f"coach/{USER}/{CONV}/a.jpg": b"a",
            f"coach/{USER}/{CONV}/sub/b.jpg": b"b",
            f"coach/{USER}/other-conv/c.jpg": b"c",
        })},
    )
    app.dependency_overrides[get_current_athlete] = lambda: ATHLETE
    app.dependency_overrides[get_user_config] = _free_config
    app.dependency_overrides[get_user_db] = lambda: db
    app.dependency_overrides[get_admin_db] = lambda: db
    with TestClient(app) as c:
        yield c, db
    app.dependency_overrides = {}


def test_free_user_can_list_and_read_conversations(free_coach_client):
    client, _db = free_coach_client
    res = client.get("/v1/coach/conversations")
    assert res.status_code == 200
    assert [c["id"] for c in res.json()["conversations"]] == [CONV]
    res = client.get(f"/v1/coach/conversations/{CONV}/messages")
    assert res.status_code == 200
    assert res.json()["messages"][0]["content"] == "hi"


def test_free_user_can_list_and_delete_memories(free_coach_client):
    client, db = free_coach_client
    assert client.get("/v1/coach/memories").status_code == 200
    res = client.delete("/v1/coach/memories/33333333-3333-3333-3333-333333333333")
    assert res.status_code == 200 and res.json()["deleted"] == 1
    assert db.tables["coach_memories"] == []


def test_free_user_memory_correction_clears_embedding_without_model_call(free_coach_client, monkeypatch):
    from app.services import memory

    def _boom(_t):
        raise AssertionError("no embedding call for a free account")

    monkeypatch.setattr(memory, "_embedding_or_none", _boom)
    client, db = free_coach_client
    db.tables["coach_memories"][0]["embedding"] = [0.2] * 4
    res = client.patch("/v1/coach/memories/33333333-3333-3333-3333-333333333333", json={"content": "right knee"})
    assert res.status_code == 200
    row = db.tables["coach_memories"][0]
    assert row["content"] == "right knee" and row["embedding"] is None


def test_free_user_can_delete_conversation_and_its_photos(free_coach_client):
    client, db = free_coach_client
    res = client.delete(f"/v1/coach/conversations/{CONV}")
    assert res.status_code == 200
    assert res.json()["removed_files"] == 2
    assert db.tables["coach_conversations"] == []
    remaining = set(db.storage.buckets["coach-uploads"].files)
    assert remaining == {f"coach/{USER}/other-conv/c.jpg"}


def test_delete_conversation_removes_linked_photos_outside_its_folder(free_coach_client, monkeypatch):
    from app.services import ai_coach

    client, db = free_coach_client
    db.tables["coach_messages"][0]["image_urls"] = ["https://x/photo"]
    monkeypatch.setattr(
        ai_coach, "_coach_upload_path",
        lambda url, owner_uid=None: f"coach/{owner_uid}/other-conv/c.jpg",
    )
    res = client.delete(f"/v1/coach/conversations/{CONV}")
    assert res.status_code == 200 and res.json()["removed_files"] == 3
    assert db.storage.buckets["coach-uploads"].files == {}


def test_delete_someone_elses_conversation_deletes_nothing(free_coach_client):
    client, db = free_coach_client
    other = "bbbbbbbb-bbbb-cccc-dddd-eeeeeeeeeeee"
    db.tables["coach_conversations"].append({"id": other, "athlete_id": "not-me"})
    db.tables["coach_messages"].append(
        {"id": "m9", "athlete_id": "not-me", "conversation_id": other, "image_urls": ["https://x/y"]}
    )
    res = client.delete(f"/v1/coach/conversations/{other}")
    assert res.status_code == 200 and res.json()["removed_files"] == 0
    assert len(db.tables["coach_conversations"]) == 2
    assert db.storage.buckets["coach-uploads"].removed == []


def test_delete_conversation_twice_is_fine(free_coach_client):
    client, _db = free_coach_client
    assert client.delete(f"/v1/coach/conversations/{CONV}").status_code == 200
    assert client.delete(f"/v1/coach/conversations/{CONV}").status_code == 200


def test_delete_conversation_storage_failure_still_deletes_rows(free_coach_client):
    client, db = free_coach_client

    class _Broken:
        def from_(self, _b):
            raise RuntimeError("storage down")

    db.storage = _Broken()
    res = client.delete(f"/v1/coach/conversations/{CONV}")
    assert res.status_code == 200 and res.json()["removed_files"] == -1
    assert db.tables["coach_conversations"] == []


def test_free_user_still_cannot_create_conversation(free_coach_client):
    client, _db = free_coach_client
    res = client.post("/v1/coach/conversations", json={"title": "new"})
    assert res.status_code == 403


class _RlsRefused(Exception):
    code = "42501"


def test_mark_read_refused_by_rls_is_not_an_error(free_coach_client, monkeypatch):
    client, db = free_coach_client

    def _refuse(self):
        raise _RlsRefused("new row violates row-level security policy")

    monkeypatch.setattr(_Q, "execute", _refuse)
    assert client.post(f"/v1/coach/conversations/{CONV}/read").status_code == 200


def test_mark_read_other_errors_still_surface(free_coach_client):
    client, db = free_coach_client
    db.fail.add("coach_conversations")
    assert client.post(f"/v1/coach/conversations/{CONV}/read").status_code == 500


# ---------------------------------------------------------------------------
# DELETE /v1/biometrics/day/{date}
# ---------------------------------------------------------------------------


@pytest.fixture
def bio_client():
    db = _Db(tables={
        "biometrics": [
            {"id": "b1", "athlete_id": ATHLETE, "date": "2026-12-30"},
            {"id": "b2", "athlete_id": ATHLETE, "date": "2026-12-29"},
            {"id": "bx", "athlete_id": "other", "date": "2026-12-30"},
        ],
        "sleep_periods": [{"id": "s1", "athlete_id": ATHLETE, "date": "2026-12-30"}],
        "sleep_stage_segments": [{"id": "g1", "athlete_id": ATHLETE, "date": "2026-12-30"}],
        "heart_rate_series": [{"id": "h1", "athlete_id": ATHLETE, "date": "2026-12-30"}],
    })
    app.dependency_overrides[get_current_athlete] = lambda: ATHLETE
    app.dependency_overrides[get_user_db] = lambda: db
    with TestClient(app) as c:
        yield c, db
    app.dependency_overrides = {}


def test_delete_biometrics_day(bio_client):
    client, db = bio_client
    res = client.delete("/v1/biometrics/day/2026-12-30")
    assert res.status_code == 200
    assert res.json()["deleted"] == {
        "biometrics": 1, "sleep_periods": 1, "sleep_stage_segments": 1, "heart_rate_series": 1,
    }
    assert [r["id"] for r in db.tables["biometrics"]] == ["b2", "bx"]
    assert db.tables["sleep_periods"] == []


def test_delete_biometrics_day_missing_is_404(bio_client):
    client, _db = bio_client
    assert client.delete("/v1/biometrics/day/2020-01-01").status_code == 404


def test_delete_biometrics_day_bad_date_is_422(bio_client):
    client, _db = bio_client
    assert client.delete("/v1/biometrics/day/not-a-date").status_code == 422


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------


def test_rls_migration_relaxes_read_and_delete_only():
    sql = (MIGRATIONS / "20261231224421_user_rights_read_delete_chats.sql").read_text().lower()
    assert "'coach_conversations'" in sql and "'coach_messages'" in sql
    assert "training_plans'" not in sql
    assert re.search(r"alter policy premium_only on public\.%i to authenticated\s+using \(true\)\s+with check \(\(select public\.has_premium_access\(\)\)\)", sql)
    assert not re.search(r"drop\s+policy", sql)


def test_conversation_list_pages(free_coach_client):
    client, db = free_coach_client
    db.tables["coach_conversations"] = [
        {"id": f"c{i}", "athlete_id": ATHLETE, "title": f"t{i}"} for i in range(3)
    ] + [{"id": "empty", "athlete_id": ATHLETE, "coach_messages": [{"count": 0}]}]
    first = client.get("/v1/coach/conversations?limit=2").json()
    assert [c["id"] for c in first["conversations"]] == ["c0", "c1"]
    assert first["next_offset"] == 2
    second = client.get(f"/v1/coach/conversations?limit=2&offset={first['next_offset']}").json()
    assert [c["id"] for c in second["conversations"]] == ["c2"]  # the empty chat is skipped
    assert second["next_offset"] is None
