"""Emailed "Download my data": POST /v1/account/export, the background job, the
download link, retention and account-deletion cleanup (account_export_jobs.py)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.config import settings
from app.dependencies import (
    REAUTH_REQUIRED_DETAIL,
    get_admin_db,
    get_current_athlete,
    get_recently_authenticated_user,
    get_user_db,
)
from app.main import app
from app.services import account_deletion, account_export_jobs as jobs, background, resend_service, retention

from tests.test_account_export import ATHLETE, MIGRATIONS, USER, _Bucket, _auth_user, _read_zip, _seed_db

EXPORTS = "account-exports"
NOW = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)


class _ExportBucket(_Bucket):
    """_Bucket plus upload and signed URLs."""

    def __init__(self, files=None):
        super().__init__(files or {})
        self.signed: list[tuple] = []
        self.fail_upload = False

    def upload(self, path, file, _opts=None):
        if self.fail_upload:
            raise RuntimeError("storage down")
        self.files[path] = Path(file).read_bytes() if isinstance(file, str) else bytes(file)
        return {"path": path}

    def create_signed_url(self, path, expires_in, options=None):
        self.signed.append((path, expires_in, options))
        return {"signedURL": f"http://kong:8000/storage/v1/object/sign/{EXPORTS}/{path}?token=t&download={options['download']}"}


def _db():
    db = _seed_db()
    db.storage.buckets[EXPORTS] = _ExportBucket()
    return db


def _job(db, **kw):
    row = {
        "id": str(uuid.uuid4()), "user_id": USER, "status": "ready", "storage_path": None,
        "created_at": NOW.isoformat(), "expires_at": (NOW + jobs.EXPORT_TTL).isoformat(),
    }
    row.update(kw)
    db.tables.setdefault(jobs.TABLE, []).append(row)
    return row


@pytest.fixture
def sent(monkeypatch):
    out: list[dict] = []

    async def _send(to, subject, text, html=None):
        out.append({"to": to, "subject": subject, "text": text, "html": html})
        return True

    monkeypatch.setattr(resend_service, "send_email", _send)
    return out


@pytest.fixture
def client(monkeypatch):
    db = _db()
    spawned: list = []

    def _spawn(coro, **_k):
        spawned.append(coro)
        coro.close()  # the job itself is tested directly below

    monkeypatch.setattr(background, "spawn", _spawn)
    app.dependency_overrides[get_current_athlete] = lambda: ATHLETE
    app.dependency_overrides[get_recently_authenticated_user] = lambda: _auth_user()
    app.dependency_overrides[get_user_db] = lambda: db
    app.dependency_overrides[get_admin_db] = lambda: db
    with TestClient(app) as c:
        yield c, db, spawned
    app.dependency_overrides = {}


# ---------------------------------------------------------------------------
# POST /v1/account/export
# ---------------------------------------------------------------------------


def test_request_queues_a_job(client):
    c, db, spawned = client
    res = c.post("/v1/account/export")
    assert res.status_code == 202
    body = res.json()
    assert body["status"] == "queued"
    rows = db.tables[jobs.TABLE]
    assert len(rows) == 1 and rows[0]["id"] == body["job_id"]
    assert rows[0]["user_id"] == USER and rows[0]["status"] == "queued"
    created = datetime.fromisoformat(rows[0]["created_at"])
    assert datetime.fromisoformat(rows[0]["expires_at"]) - created == timedelta(days=7)
    assert len(spawned) == 1


def test_request_needs_recent_sign_in(client):
    c, db, spawned = client

    def _stale():
        raise HTTPException(status_code=401, detail=REAUTH_REQUIRED_DETAIL)

    app.dependency_overrides[get_recently_authenticated_user] = _stale
    res = c.post("/v1/account/export")
    assert res.status_code == 401
    assert res.json()["detail"] == REAUTH_REQUIRED_DETAIL
    assert not db.tables.get(jobs.TABLE) and not spawned


def test_request_refuses_mismatched_user(client):
    c, db, _spawned = client
    app.dependency_overrides[get_recently_authenticated_user] = lambda: _auth_user("someone-else")
    assert c.post("/v1/account/export").status_code == 403
    assert not db.tables.get(jobs.TABLE)


def test_one_export_in_progress(client):
    c, db, spawned = client
    assert c.post("/v1/account/export").status_code == 202
    res = c.post("/v1/account/export")
    assert res.status_code == 409
    assert "already putting your data together" in res.json()["detail"]
    assert len(db.tables[jobs.TABLE]) == 1 and len(spawned) == 1


def test_one_export_a_day_unless_it_failed(client):
    c, db, _spawned = client
    now = datetime.now(timezone.utc)
    _job(db, status="ready", created_at=(now - timedelta(hours=3)).isoformat())
    res = c.post("/v1/account/export")
    assert res.status_code == 429
    assert "last 24 hours" in res.json()["detail"]

    db.tables[jobs.TABLE][0]["status"] = "failed"
    assert c.post("/v1/account/export").status_code == 202


def test_a_day_old_export_doesnt_block(client):
    c, db, _spawned = client
    _job(db, status="ready", created_at=(datetime.now(timezone.utc) - timedelta(hours=25)).isoformat())
    assert c.post("/v1/account/export").status_code == 202


def test_a_job_a_dead_pod_left_running_doesnt_block(client):
    c, db, _spawned = client
    stuck = _job(db, status="running", created_at=(datetime.now(timezone.utc) - timedelta(hours=3)).isoformat())
    assert c.post("/v1/account/export").status_code == 202
    assert stuck["status"] == "failed" and stuck["error"] == jobs.STALE_ERROR


def test_a_long_queue_wait_then_a_running_build_is_not_stale():
    now = datetime.now(timezone.utc)
    job = {"status": "running", "created_at": (now - timedelta(hours=3)).isoformat(),
           "started_at": (now - timedelta(minutes=30)).isoformat()}
    assert not jobs.is_stale(job, now)
    assert jobs.is_stale({**job, "started_at": (now - timedelta(hours=2, minutes=1)).isoformat()}, now)
    assert not jobs.is_stale({"status": "queued", "created_at": (now - timedelta(hours=3)).isoformat()}, now)
    assert jobs.is_stale({"status": "queued", "created_at": (now - timedelta(hours=7)).isoformat()}, now)


def test_racing_insert_is_in_progress(client, monkeypatch):
    c, _db_, _spawned = client

    def _dup(*_a, **_k):
        raise jobs.ExportInProgress()

    monkeypatch.setattr(jobs, "create_job", _dup)
    assert c.post("/v1/account/export").status_code == 409


def test_old_streaming_get_still_works_and_is_deprecated(client):
    c, _db_, _spawned = client
    res = c.get("/v1/account/export")
    assert res.status_code == 200 and res.headers["content-type"] == "application/zip"
    op = app.openapi()["paths"]["/v1/account/export"]
    assert op["get"].get("deprecated") is True
    assert not op["post"].get("deprecated")


# ---------------------------------------------------------------------------
# The background job
# ---------------------------------------------------------------------------


def _run(db, job):
    return asyncio.run(jobs.run_job(db, job, ATHLETE, _auth_user()))


def test_job_stores_the_zip_and_emails_only_a_link(sent, monkeypatch):
    monkeypatch.setattr(settings, "WEB_APP_URL", "https://app.astrapheai.com/")
    db = _db()
    job = jobs.create_job(db, USER)
    assert _run(db, job) == "ready"

    row = db.tables[jobs.TABLE][0]
    path = f"{USER}/{job['id']}.zip"
    assert row["status"] == "ready" and row["storage_path"] == path and row["ready_at"] and row["started_at"]
    zf = _read_zip(db.storage.buckets[EXPORTS].files[path])
    assert "recipients.json" in zf.namelist() and "data/account_export_jobs.json" in zf.namelist()

    assert len(sent) == 1
    mail = sent[0]
    assert mail["to"] == "runner@example.com"
    link = f"https://app.astrapheai.com/profile/privacy/export?job={job['id']}"
    assert link in mail["text"] and link in mail["html"]
    assert "UTC" in mail["text"]  # the expiry time
    for body in (mail["text"], mail["html"]):
        # No data: nothing from the account's tables or files, no signed URL.
        assert "Left knee" not in body and "hrv" not in body and "whoop" not in body.lower()
        assert "token=" not in body and "storage/v1" not in body


def test_failed_build_marks_the_job_failed_and_sends_nothing(sent):
    db = _db()
    db.storage.buckets[EXPORTS].fail_upload = True
    job = jobs.create_job(db, USER)
    assert _run(db, job) == "failed"
    row = db.tables[jobs.TABLE][0]
    assert row["status"] == "failed" and row["error"] == jobs.BUILD_ERROR
    assert not sent
    # A failed export doesn't hold up the next one.
    jobs.create_job(db, USER)


def test_email_failure_fails_the_job_and_removes_the_file(monkeypatch):
    async def _down(*_a, **_k):
        return False

    monkeypatch.setattr(resend_service, "send_email", _down)
    db = _db()
    job = jobs.create_job(db, USER)
    assert _run(db, job) == "failed"
    row = db.tables[jobs.TABLE][0]
    assert row["status"] == "failed" and row["error"] == jobs.EMAIL_ERROR
    assert row["storage_path"] is None
    assert not db.storage.buckets[EXPORTS].files


def test_export_size_cap_comes_from_settings(sent, monkeypatch):
    monkeypatch.setattr(settings, "ACCOUNT_EXPORT_MAX_BYTES", 4)
    db = _db()
    job = jobs.create_job(db, USER)
    assert _run(db, job) == "ready"
    import json

    zf = _read_zip(db.storage.buckets[EXPORTS].files[f"{USER}/{job['id']}.zip"])
    omitted = json.loads(zf.read("manifest.json"))["omitted"]
    assert any(o.get("reason") == "too large for the download" for o in omitted)


def test_account_deleted_while_building_leaves_no_file(sent, monkeypatch):
    db = _db()
    job = jobs.create_job(db, USER)
    real = jobs.build_and_upload

    def _build_then_delete(*a, **k):
        path = real(*a, **k)
        db.tables[jobs.TABLE].clear()  # ON DELETE CASCADE from auth.users
        return path

    monkeypatch.setattr(jobs, "build_and_upload", _build_then_delete)
    assert _run(db, job) == "gone"
    assert not db.storage.buckets[EXPORTS].files and not sent


# ---------------------------------------------------------------------------
# GET /v1/account/export/{job_id}/download
# ---------------------------------------------------------------------------


def test_download_returns_a_short_lived_public_url(client, monkeypatch):
    monkeypatch.setattr(settings, "SUPABASE_URL", "http://kong:8000")
    monkeypatch.setattr(settings, "SUPABASE_PUBLIC_URL", "https://db.astrapheai.com")
    c, db, _spawned = client
    job = _job(db, storage_path=f"{USER}/x.zip", expires_at=(datetime.now(timezone.utc) + timedelta(days=6)).isoformat())
    res = c.get(f"/v1/account/export/{job['id']}/download")
    assert res.status_code == 200
    body = res.json()
    assert body["url"].startswith("https://db.astrapheai.com/storage/v1/object/sign/account-exports/")
    assert body["expires_in"] == 300
    assert body["filename"].startswith("astraphe-data-") and body["filename"].endswith(".zip")
    assert res.headers["cache-control"] == "no-store"
    assert db.storage.buckets[EXPORTS].signed == [(f"{USER}/x.zip", 300, {"download": body["filename"]})]


def test_download_does_not_need_a_fresh_sign_in(client):
    c, db, _spawned = client

    def _stale():
        raise HTTPException(status_code=401, detail=REAUTH_REQUIRED_DETAIL)

    app.dependency_overrides[get_recently_authenticated_user] = _stale
    job = _job(db, storage_path=f"{USER}/x.zip", expires_at=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat())
    assert c.get(f"/v1/account/export/{job['id']}/download").status_code == 200


def test_download_is_owner_only(client):
    c, db, _spawned = client
    job = _job(db, user_id="someone-else", storage_path="someone-else/x.zip",
               expires_at=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat())
    assert c.get(f"/v1/account/export/{job['id']}/download").status_code == 404
    assert not db.storage.buckets[EXPORTS].signed
    assert c.get(f"/v1/account/export/{uuid.uuid4()}/download").status_code == 404
    assert c.get("/v1/account/export/not-a-uuid/download").status_code == 422


def test_download_410_once_expired(client):
    c, db, _spawned = client
    past = _job(db, storage_path=f"{USER}/x.zip", expires_at=(datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat())
    res = c.get(f"/v1/account/export/{past['id']}/download")
    assert res.status_code == 410 and "expired" in res.json()["detail"]
    marked = _job(db, status="expired", expires_at=(datetime.now(timezone.utc) - timedelta(days=2)).isoformat())
    assert c.get(f"/v1/account/export/{marked['id']}/download").status_code == 410
    failed = _job(db, status="failed", expires_at=(datetime.now(timezone.utc) + timedelta(days=2)).isoformat())
    assert c.get(f"/v1/account/export/{failed['id']}/download").status_code == 410
    assert not db.storage.buckets[EXPORTS].signed


def test_download_409_while_not_ready(client):
    c, db, _spawned = client
    job = _job(db, status="running", created_at=datetime.now(timezone.utc).isoformat(),
               expires_at=(datetime.now(timezone.utc) + timedelta(days=7)).isoformat())
    res = c.get(f"/v1/account/export/{job['id']}/download")
    assert res.status_code == 409 and "isn't ready yet" in res.json()["detail"]


# ---------------------------------------------------------------------------
# Retention and account deletion
# ---------------------------------------------------------------------------


def test_retention_removes_expired_exports():
    db = _db()
    bucket = db.storage.buckets[EXPORTS]
    bucket.files.update({f"{USER}/old.zip": b"PK", f"{USER}/new.zip": b"PK"})
    old = _job(db, storage_path=f"{USER}/old.zip", expires_at=(NOW - timedelta(hours=1)).isoformat())
    new = _job(db, storage_path=f"{USER}/new.zip", expires_at=(NOW + timedelta(days=3)).isoformat())
    ancient = _job(db, status="expired", expires_at=(NOW - timedelta(days=40)).isoformat())
    stuck = _job(db, status="running", created_at=(NOW - timedelta(hours=5)).isoformat(),
                 expires_at=(NOW + timedelta(days=6)).isoformat())

    out = retention.run_retention(db, NOW)
    assert out["account_exports"] == 3
    assert set(bucket.files) == {f"{USER}/new.zip"}
    assert old["status"] == "expired" and old["storage_path"] is None
    assert new["status"] == "ready"
    assert stuck["status"] == "failed"
    ids = {r["id"] for r in db.tables[jobs.TABLE]}
    assert ancient["id"] not in ids and old["id"] in ids
    # A second pass has nothing left to do.
    assert retention.run_retention(db, NOW)["account_exports"] == 0


def test_retention_skips_only_what_storage_failed_on(monkeypatch):
    monkeypatch.setattr(jobs, "_REMOVE_CHUNK", 1)
    db = _db()
    bucket = db.storage.buckets[EXPORTS]
    bucket.files.update({f"{USER}/a.zip": b"PK", f"{USER}/b.zip": b"PK", f"{USER}/f.zip": b"PK"})
    a = _job(db, storage_path=f"{USER}/a.zip", expires_at=(NOW - timedelta(hours=1)).isoformat())
    b = _job(db, storage_path=f"{USER}/b.zip", expires_at=(NOW - timedelta(hours=1)).isoformat())
    failed = _job(db, status="failed", storage_path=f"{USER}/f.zip", expires_at=(NOW + timedelta(days=1)).isoformat())
    ancient = _job(db, status="expired", expires_at=(NOW - timedelta(days=40)).isoformat())
    real_remove = bucket.remove

    def _flaky(paths):
        if paths == [f"{USER}/a.zip"]:
            raise RuntimeError("storage 503")
        real_remove(paths)

    bucket.remove = _flaky
    jobs.prune_account_exports(db, NOW)
    assert a["status"] == "ready" and a["storage_path"]  # retried tomorrow
    assert b["status"] == "expired" and f"{USER}/b.zip" not in bucket.files
    assert failed["storage_path"] is None and f"{USER}/f.zip" not in bucket.files
    assert ancient["id"] not in {r["id"] for r in db.tables[jobs.TABLE]}  # the rest still ran

    bucket.remove = real_remove
    jobs.prune_account_exports(db, NOW)
    assert a["status"] == "expired" and not bucket.files


def test_account_deletion_removes_export_files():
    db = _db()
    db.storage.buckets[EXPORTS].files.update({f"{USER}/a.zip": b"PK", "someone-else/b.zip": b"PK"})
    removed = account_deletion.delete_storage_objects(db, ATHLETE, USER)
    assert removed[EXPORTS] == 1
    assert set(db.storage.buckets[EXPORTS].files) == {"someone-else/b.zip"}


def test_account_deletion_retry_queue_covers_export_files(monkeypatch):
    from app.services import cleanup_queue

    db = _db()
    bucket = db.storage.buckets[EXPORTS]
    bucket.files[f"{USER}/a.zip"] = b"PK"
    real_remove = bucket.remove
    queued: list = []

    def _down(_paths):
        raise RuntimeError("storage down")

    bucket.remove = _down
    monkeypatch.setattr(cleanup_queue, "enqueue_storage_cleanup", lambda *a: queued.append(a) or True)
    account_deletion.delete_storage_objects_or_queue(db, ATHLETE, USER)
    assert queued and EXPORTS in queued[0][3]

    bucket.remove = real_remove
    assert asyncio.run(cleanup_queue._run_storage(db, {"athlete_id": ATHLETE, "user_id": USER}))
    assert not bucket.files


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------


def test_migration_private_bucket_owner_read_only():
    sql = next(MIGRATIONS.glob("*_account_export_jobs.sql")).read_text()
    assert "REFERENCES auth.users (id) ON DELETE CASCADE" in sql
    assert "ENABLE ROW LEVEL SECURITY" in sql
    assert "USING (user_id = (SELECT auth.uid()))" in sql
    assert "GRANT SELECT ON TABLE public.account_export_jobs TO authenticated" in sql
    assert "('account-exports', 'account-exports', false" in sql
    assert sql.count("AS RESTRICTIVE") == 4
