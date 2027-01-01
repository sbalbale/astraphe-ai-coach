"""
Emailed "Download my data": the export is built in the background, stored privately, and
the person gets an email with a link back to the app (no data, no attachment).

In-app browsers, and the iPhone app's web view most of all, handle a large zip download
badly, so the app no longer downloads the export itself (the streaming
GET /v1/account/export stays for API clients; routers/account_export.py).

Flow
----
1. POST /v1/account/export (fresh sign-in) calls create_job: at most one export in
   progress per user (also a unique index), and at most one per EXPORT_COOLDOWN unless
   the previous one failed. The row starts 'queued'.
2. run_job, spawned in the background on the API pod, waits for a build slot, marks the
   job 'running', writes the zip with account_export.write_export to a temp file,
   uploads it to the private ``account-exports`` bucket at ``<user_id>/<job_id>.zip``,
   marks it 'ready' and emails the link ``{WEB_APP_URL}/profile/privacy/export?job=<id>``.
   A failed build or email marks it 'failed' (with a short error) and removes the file,
   and the person can ask again at once.
3. GET /v1/account/export/{job_id}/download (signed in, owner only) returns a signed
   Storage URL valid for SIGNED_URL_SECONDS. 410 once the export has expired.

Lifetime: an export expires EXPORT_TTL after it was requested. The daily retention job
(services/retention.py: prune_account_exports) removes expired files and marks the rows
'expired' (so an old link still answers 410), deletes rows ROW_KEEP_AFTER_EXPIRY later,
and fails jobs left 'queued'/'running' by a pod that died (JOB_STALE_AFTER after they
started, QUEUED_STALE_AFTER if they never did). Account
deletion removes the files (account_deletion.delete_storage_objects, with its retry
queue); the rows go with auth.users (ON DELETE CASCADE).

A job runs in the API process that accepted it: a pod restart mid-build leaves it
'queued'/'running' until it's stale, and then it counts as failed (no cooldown).
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
import tempfile
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

logger = logging.getLogger(__name__)

BUCKET = "account-exports"
TABLE = "account_export_jobs"
ACTIVE_STATUSES = ("queued", "running")

EXPORT_TTL = timedelta(days=7)
EXPORT_COOLDOWN = timedelta(hours=24)
SIGNED_URL_SECONDS = 300
# A running job not finished this long after it started died with its pod. A queued job
# (waiting for a build slot) gets QUEUED_STALE_AFTER from when it was requested.
JOB_STALE_AFTER = timedelta(hours=2)
QUEUED_STALE_AFTER = timedelta(hours=6)
# Batch size for the retention pass (PostgREST returns at most 1000 rows a request).
_PRUNE_BATCH = 500
_PRUNE_MAX_BATCHES = 20
# How long an expired/failed row is kept (so an old emailed link says "expired", not
# "not found") before retention deletes it.
ROW_KEEP_AFTER_EXPIRY = timedelta(days=30)
# Exports built at once by this process: each reads every table and stored file.
MAX_CONCURRENT_BUILDS = 2
_build_slots: Optional[asyncio.Semaphore] = None

STALE_ERROR = "The export was interrupted."
BUILD_ERROR = "Couldn't put the export together."
EMAIL_ERROR = "Couldn't send the email."
_REMOVE_CHUNK = 100


class ExportInProgress(Exception):
    """An export for this user is already queued or running."""


class ExportTooSoon(Exception):
    """An export was requested less than EXPORT_COOLDOWN ago and didn't fail."""

    def __init__(self, next_at: datetime):
        super().__init__("export requested too recently")
        self.next_at = next_at


def _slots() -> asyncio.Semaphore:
    global _build_slots
    if _build_slots is None:
        _build_slots = asyncio.Semaphore(MAX_CONCURRENT_BUILDS)
    return _build_slots


def _now() -> datetime:
    return datetime.now(timezone.utc)


def parse_ts(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def storage_path(user_id: str, job_id: str) -> str:
    if not user_id or not job_id or "/" in user_id or "/" in job_id:
        raise ValueError("bad export path ids")
    return f"{user_id}/{job_id}.zip"


def download_link(job_id: str) -> str:
    from app.config import settings

    base = (settings.WEB_APP_URL or "https://app.astrapheai.com").strip().rstrip("/")
    return f"{base}/profile/privacy/export?job={job_id}"


def is_stale(job: dict, now: Optional[datetime] = None) -> bool:
    """A queued/running job its pod can no longer be working on: running for more than
    JOB_STALE_AFTER since it started, or queued QUEUED_STALE_AFTER since it was asked for."""
    now = now or _now()
    status = job.get("status")
    if status == "running":
        since = parse_ts(job.get("started_at")) or parse_ts(job.get("created_at"))
        return since is not None and now - since > JOB_STALE_AFTER
    if status == "queued":
        created = parse_ts(job.get("created_at"))
        return created is not None and now - created > QUEUED_STALE_AFTER
    return False


def is_expired(job: dict, now: Optional[datetime] = None) -> bool:
    if job.get("status") == "expired":
        return True
    expires = parse_ts(job.get("expires_at"))
    return expires is not None and expires <= (now or _now())


def _is_unique_violation(exc: Exception) -> bool:
    text = str(exc)
    return "23505" in text or "duplicate key" in text


# --- requesting -------------------------------------------------------------------------


def _user_jobs(db: Any, user_id: str) -> list[dict]:
    # Few rows per user (at most one a day, deleted ~37 days after they're made).
    res = db.table(TABLE).select("id,status,created_at,started_at,expires_at").eq("user_id", user_id).execute()
    return list(getattr(res, "data", None) or [])


def _fail_job(db: Any, job_id: str, error: str, *, only_active: bool = True, clear_path: bool = False) -> None:
    payload: dict[str, Any] = {"status": "failed", "error": error[:500]}
    if clear_path:
        payload["storage_path"] = None
    q = db.table(TABLE).update(payload).eq("id", job_id)
    if only_active:
        q = q.in_("status", list(ACTIVE_STATUSES))
    q.execute()


def create_job(db: Any, user_id: str, now: Optional[datetime] = None) -> dict:
    """Insert a 'queued' job for ``user_id`` and return it. Raises ExportInProgress or
    ExportTooSoon. A job a dead pod left behind is failed first (it doesn't block)."""
    now = now or _now()
    active = False
    latest_ok: Optional[datetime] = None
    for job in _user_jobs(db, user_id):
        status = job.get("status")
        if status in ACTIVE_STATUSES:
            if is_stale(job, now):
                _fail_job(db, str(job["id"]), STALE_ERROR)
                continue
            active = True
        elif status != "failed":
            created = parse_ts(job.get("created_at"))
            if created is not None and now - created < EXPORT_COOLDOWN and (latest_ok is None or created > latest_ok):
                latest_ok = created
    if active:
        raise ExportInProgress()
    if latest_ok is not None:
        raise ExportTooSoon(latest_ok + EXPORT_COOLDOWN)
    row = {
        "user_id": user_id,
        "status": "queued",
        "created_at": now.isoformat(),
        "expires_at": (now + EXPORT_TTL).isoformat(),
    }
    try:
        res = db.table(TABLE).insert(row).execute()
    except Exception as e:  # noqa: BLE001
        if _is_unique_violation(e):  # a second request raced this one
            raise ExportInProgress() from e
        raise
    data = getattr(res, "data", None) or []
    if not data or not data[0].get("id"):
        raise RuntimeError("export job insert returned no row")
    return data[0]


# --- running ----------------------------------------------------------------------------


def _mark_running(db: Any, job_id: str) -> bool:
    res = (
        db.table(TABLE)
        .update({"status": "running", "started_at": _now().isoformat()})
        .eq("id", job_id)
        .eq("status", "queued")
        .execute()
    )
    return bool(getattr(res, "data", None))


def _mark_ready(db: Any, job_id: str, path: str, now: datetime) -> bool:
    res = (
        db.table(TABLE)
        .update({"status": "ready", "storage_path": path, "ready_at": now.isoformat(), "error": None})
        .eq("id", job_id)
        .eq("status", "running")
        .execute()
    )
    return bool(getattr(res, "data", None))


def remove_files(db: Any, paths: list[str]) -> None:
    paths = [p for p in paths if p]
    if not paths:
        return
    bucket = db.storage.from_(BUCKET)
    for i in range(0, len(paths), _REMOVE_CHUNK):
        bucket.remove(paths[i : i + _REMOVE_CHUNK])


def _remove_quietly(db: Any, path: str) -> bool:
    try:
        remove_files(db, [path])
        return True
    except Exception:  # noqa: BLE001 - retention catches leftovers via the row
        logger.warning("[account.export] removing %s failed", path, exc_info=True)
        return False


def build_and_upload(db: Any, job_id: str, user_id: str, athlete_id: str, auth_user: Any) -> str:
    """Write the zip to a temp file and upload it; returns the storage path."""
    from app.config import settings
    from app.services.account_export import write_export

    path = storage_path(user_id, job_id)
    fd, tmp = tempfile.mkstemp(prefix="astraphe-export-", suffix=".zip")
    try:
        with os.fdopen(fd, "wb") as fp:
            # Stored files past the cap are listed in the manifest instead of included, so
            # the zip stays under Storage's upload limit (see ACCOUNT_EXPORT_MAX_BYTES).
            manifest = write_export(fp, db, athlete_id, auth_user, max_bytes=settings.ACCOUNT_EXPORT_MAX_BYTES)
        size = os.path.getsize(tmp)
        db.storage.from_(BUCKET).upload(
            path,
            tmp,
            {"content-type": "application/zip", "cache-control": "no-store", "upsert": "true"},
        )
        logger.info(
            "[account.export] stored job_id=%s bytes=%s rows=%s omitted=%s",
            job_id, size, sum((manifest.get("tables") or {}).values()), len(manifest.get("omitted") or []),
        )
        return path
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _when(ts: datetime) -> str:
    """'January 7, 2027 at 3:04 AM UTC'."""
    t = ts.astimezone(timezone.utc)
    return t.strftime("%B %-d, %Y at %-I:%M %p UTC")


def ready_email(link: str, expires_at: datetime) -> tuple[str, str, str]:
    """(subject, text, html) for the "your data is ready" email. Only a link to the app:
    no data, no attachment. Same look as the billing emails (billing_notices._render)."""
    from app.services.account_export import PRIVACY_CONTACT

    subject = "Your Astraphe AI data is ready"
    paras = [
        "The copy of your data you asked for is ready: everything we hold about you, plus the "
        "list of companies we share it with.",
        f"Download it here: {link}",
        f"The link works until {_when(expires_at)}, and you'll need to be signed in to "
        "Astraphe AI to use it. The file holds health data, so keep it somewhere safe.",
        "If you didn't ask for this, sign in and change your password, and tell us at "
        f"{PRIVACY_CONTACT}.",
    ]
    footer = [
        "You're receiving this because someone signed in to your Astraphe AI account asked for a copy "
        "of its data. This is a transactional message about your account, not marketing.",
    ]
    text = "\n\n".join(paras + footer)
    e = html.escape
    body = "".join(
        f'<p style="margin:0 0 14px;font-size:15px;line-height:1.6;color:#EDEBE6;">{e(p)}</p>'
        for p in paras[:1]
    )
    body += (
        f'<p style="margin:8px 0 22px;"><a href="{e(link, quote=True)}" '
        'style="display:inline-block;padding:12px 22px;border-radius:10px;background-color:#EDEBE6;'
        'color:#0E0E10;font-size:15px;font-weight:500;text-decoration:none;">Download my data</a></p>'
    )
    body += "".join(
        f'<p style="margin:0 0 14px;font-size:15px;line-height:1.6;color:#EDEBE6;">{e(p)}</p>'
        for p in paras[2:]
    )
    foot = "".join(
        f'<p style="margin:0 0 10px;font-size:13px;line-height:1.5;color:rgba(237,235,230,0.6);">{e(p)}</p>'
        for p in footer
    )
    html_body = f"""<!DOCTYPE html>
<html lang="en">
<body style="margin:0;padding:0;background-color:#0E0E10;font-family:system-ui,-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background-color:#0E0E10;padding:40px 16px;">
    <tr><td align="center">
      <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:600px;background-color:#141416;border:1px solid rgba(255,255,255,0.08);border-radius:12px;padding:32px;">
        <tr><td>
          <h1 style="margin:0 0 20px;font-size:20px;font-weight:500;color:#EDEBE6;line-height:1.3;">{e(subject)}</h1>
          {body}
          <hr style="border:0;border-top:1px solid rgba(255,255,255,0.08);margin:20px 0;">
          {foot}
        </td></tr>
      </table>
    </td></tr>
  </table>
</body>
</html>"""
    return subject, text, html_body


async def run_job(db: Any, job: dict, athlete_id: str, auth_user: Any) -> str:
    """Build, store and email one export. Never raises; returns the job's final status
    ('ready', 'failed', or 'gone' when the row disappeared: account deleted meanwhile)."""
    from app.core.executors import run_long_blocking
    from app.services.resend_service import send_email

    job_id = str(job["id"])
    user_id = str(getattr(auth_user, "id", "") or "")
    email = getattr(auth_user, "email", None)
    expires_at = parse_ts(job.get("expires_at")) or (_now() + EXPORT_TTL)
    async with _slots():
        try:
            if not await asyncio.to_thread(_mark_running, db, job_id):
                logger.info("[account.export] job_id=%s no longer queued", job_id)
                return "gone"
        except Exception:  # noqa: BLE001
            logger.exception("[account.export] couldn't start job_id=%s", job_id)
            return "failed"
        try:
            path = await run_long_blocking(build_and_upload, db, job_id, user_id, athlete_id, auth_user)
        except Exception:  # noqa: BLE001
            logger.exception("[account.export] build failed job_id=%s", job_id)
            await _fail_quietly(db, job_id, BUILD_ERROR)
            return "failed"

    try:
        stored = await asyncio.to_thread(_mark_ready, db, job_id, path, _now())
    except Exception:  # noqa: BLE001
        logger.exception("[account.export] couldn't mark job_id=%s ready", job_id)
        await asyncio.to_thread(_remove_quietly, db, path)
        await _fail_quietly(db, job_id, BUILD_ERROR)
        return "failed"
    if not stored:
        # The row is gone (account deleted while building) or was failed/expired: the
        # file has no owner left, so it goes now.
        await asyncio.to_thread(_remove_quietly, db, path)
        return "gone"

    subject, text, html_body = ready_email(download_link(job_id), expires_at)
    sent = bool(email) and await send_email(email, subject, text, html_body)
    if not sent:
        logger.warning("[account.export] email not sent job_id=%s", job_id)
        removed = await asyncio.to_thread(_remove_quietly, db, path)
        await _fail_quietly(db, job_id, EMAIL_ERROR, only_active=False, clear_path=removed)
        return "failed"
    logger.info("[account.export] ready and emailed job_id=%s", job_id)
    return "ready"


async def _fail_quietly(
    db: Any, job_id: str, error: str, *, only_active: bool = True, clear_path: bool = False
) -> None:
    try:
        await asyncio.to_thread(_fail_job, db, job_id, error, only_active=only_active, clear_path=clear_path)
    except Exception:  # noqa: BLE001 - it goes stale and counts as failed later anyway
        logger.warning("[account.export] couldn't mark job_id=%s failed", job_id, exc_info=True)


# --- downloading ------------------------------------------------------------------------


def load_job(db: Any, job_id: str, user_id: str) -> Optional[dict]:
    """The job when it exists and belongs to ``user_id``; None otherwise (the caller
    answers 404 either way, so another person's job id reveals nothing)."""
    res = (
        db.table(TABLE)
        .select("id,user_id,status,storage_path,created_at,started_at,ready_at,expires_at")
        .eq("id", job_id)
        .eq("user_id", user_id)
        .limit(1)
        .execute()
    )
    rows = getattr(res, "data", None) or []
    return rows[0] if rows else None


def _public_url(url: str) -> str:
    """Signed URLs are built on SUPABASE_URL, which can be an in-cluster address; the
    browser needs the public one (SUPABASE_PUBLIC_URL) when it's set."""
    from app.config import settings

    internal = (settings.SUPABASE_URL or "").rstrip("/")
    public = (settings.SUPABASE_PUBLIC_URL or "").rstrip("/")
    if public and internal and url.startswith(internal + "/"):
        return public + url[len(internal):]
    return url


def signed_download_url(db: Any, job: dict) -> tuple[str, str]:
    """(url, filename): a Storage URL for the zip, valid SIGNED_URL_SECONDS, served as a
    download (Content-Disposition: attachment) named astraphe-data-<date>.zip."""
    created = parse_ts(job.get("created_at")) or _now()
    filename = f"astraphe-data-{created.strftime('%Y-%m-%d')}.zip"
    res = db.storage.from_(BUCKET).create_signed_url(
        str(job["storage_path"]), SIGNED_URL_SECONDS, {"download": filename}
    )
    url = (res.get("signedURL") or res.get("signedUrl")) if isinstance(res, dict) else None
    if not url:
        raise RuntimeError("storage returned no signed URL")
    return _public_url(str(url)), filename


# --- retention --------------------------------------------------------------------------


def _remove_each(db: Any, jobs: list[dict]) -> list[str]:
    """Remove the jobs' files; returns the ids of jobs with no file left. A failed remove
    is logged and that chunk's jobs are left for tomorrow's pass."""
    done = [str(j["id"]) for j in jobs if not j.get("storage_path")]
    with_file = [j for j in jobs if j.get("storage_path")]
    for i in range(0, len(with_file), _REMOVE_CHUNK):
        chunk = with_file[i : i + _REMOVE_CHUNK]
        try:
            remove_files(db, [str(j["storage_path"]) for j in chunk])
        except Exception:  # noqa: BLE001
            logger.warning("[retention] removing %d export files failed", len(chunk), exc_info=True)
            continue
        done.extend(str(j["id"]) for j in chunk)
    return done


def prune_account_exports(db: Any, now: Optional[datetime] = None) -> int:
    """Daily retention: remove the files of exports past their expiry and mark them
    'expired', remove files failed jobs left behind, fail jobs a dead pod left in
    progress, and delete rows ROW_KEEP_AFTER_EXPIRY past expiry. Returns the rows changed
    or deleted. Each part reads only rows that still need work, in batches, and a
    storage error skips only the files it hit."""
    now = now or _now()
    stamp = now.isoformat()
    changed = 0

    # 1. Expired: every status but 'expired' (marking one clears its storage_path).
    for _ in range(_PRUNE_MAX_BATCHES):
        res = (
            db.table(TABLE)
            .select("id,status,storage_path")
            .in_("status", ["queued", "running", "ready", "failed"])
            .lt("expires_at", stamp)
            .limit(_PRUNE_BATCH)
            .execute()
        )
        batch = list(getattr(res, "data", None) or [])
        if not batch:
            break
        done = _remove_each(db, batch)
        for i in range(0, len(done), _REMOVE_CHUNK):
            upd = (
                db.table(TABLE)
                .update({"status": "expired", "storage_path": None})
                .in_("id", done[i : i + _REMOVE_CHUNK])
                .execute()
            )
            changed += len(getattr(upd, "data", None) or [])
        if len(done) < len(batch) or len(batch) < _PRUNE_BATCH:
            break  # storage trouble (retry tomorrow) or nothing more to read

    # 2. Failed jobs whose file couldn't be removed when they failed.
    res = (
        db.table(TABLE)
        .select("id,storage_path")
        .eq("status", "failed")
        .not_.is_("storage_path", "null")
        .limit(_PRUNE_BATCH)
        .execute()
    )
    done = _remove_each(db, list(getattr(res, "data", None) or []))
    for i in range(0, len(done), _REMOVE_CHUNK):
        upd = db.table(TABLE).update({"storage_path": None}).in_("id", done[i : i + _REMOVE_CHUNK]).execute()
        changed += len(getattr(upd, "data", None) or [])

    # 3. Jobs a dead pod left queued or running (few: one active job per user).
    res = (
        db.table(TABLE)
        .select("id,status,created_at,started_at")
        .in_("status", list(ACTIVE_STATUSES))
        .limit(1000)
        .execute()
    )
    for job in getattr(res, "data", None) or []:
        if is_stale(job, now):
            _fail_job(db, str(job["id"]), STALE_ERROR)
            changed += 1

    # 4. Rows well past expiry (their files are gone by now).
    cutoff = (now - ROW_KEEP_AFTER_EXPIRY).isoformat()
    gone = db.table(TABLE).delete().eq("status", "expired").lt("expires_at", cutoff).execute()
    changed += len(getattr(gone, "data", None) or [])
    gone = (
        db.table(TABLE).delete().eq("status", "failed").is_("storage_path", "null").lt("expires_at", cutoff).execute()
    )
    changed += len(getattr(gone, "data", None) or [])
    return changed
