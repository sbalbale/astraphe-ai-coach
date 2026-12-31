"""History import: upload a Garmin Connect data export ZIP, or a FIT / GPX file, and follow
the background job that imports it (services/history_import.py).

The official Garmin API is push-only, so this is how past training gets in. The upload is
kept only until its job ends, then deleted.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from pathlib import Path as FsPath

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request

from app.config import settings
from app.dependencies import action_rate_limit, get_admin_db, get_current_athlete
from app.services import history_import
from app.services.background import spawn as spawn_background

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/imports", tags=["Imports"])

_UUID_PATTERN = r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
_JOB_COLUMNS = (
    "id,status,file_name,file_kind,file_bytes,files_found,files_processed,workouts_imported,"
    "duplicates_skipped,files_skipped,files_failed,error,created_at,started_at,finished_at,updated_at"
)
_RECENT_JOBS = 10


def _require_enabled() -> None:
    if not settings.HISTORY_IMPORT_ENABLED:
        raise HTTPException(status_code=404, detail="History import is turned off on this server.")


def _max_mb() -> int:
    return settings.HISTORY_IMPORT_MAX_UPLOAD_BYTES // (1024 * 1024)


def _active_job(db, athlete_id: str) -> dict | None:
    res = (
        db.table(history_import.JOB_TABLE)
        .select(_JOB_COLUMNS)
        .eq("athlete_id", athlete_id)
        .in_("status", list(history_import.ACTIVE_STATUSES))
        .order("created_at", desc=True)
        .limit(5)
        .execute()
    )
    for job in getattr(res, "data", None) or []:
        job = history_import.expire_if_stale(db, job)
        if job.get("status") in history_import.ACTIVE_STATUSES:
            return job
    return None


def _is_unique_violation(exc: Exception) -> bool:
    text = str(exc)
    return "23505" in text or "duplicate key" in text


@router.post(
    "",
    status_code=202,
    dependencies=[Depends(action_rate_limit("history_import", 10, 3600, "Too many imports. Try again later."))],
)
async def create_import(
    request: Request,
    filename: str = Query(..., min_length=1, max_length=1024),
    athlete_id: str = Depends(get_current_athlete),
    db=Depends(get_admin_db),
):
    """Start importing a Garmin Connect export (.zip) or a .fit / .gpx file. Returns the job;
    poll ``GET /v1/imports/{id}`` for progress.

    The request body is the file itself (``Content-Type: application/octet-stream``), named
    by ``?filename=``. Not multipart on purpose: FastAPI spools a multipart ``UploadFile`` to
    disk before any dependency runs, so anyone could make the server write ~95 MB per
    request without signing in. A raw body is read here, after auth, the rate limit, the
    feature flag and the one-job check have all passed."""
    # TODO(U3, PR #159): gate on health-data consent with Depends(require_consents(...)) once
    # that dependency is on main; it wasn't when this was written.
    _require_enabled()
    file_name = FsPath(filename.replace("\\", "/")).name[:200] or "upload"
    kind = history_import.kind_from_name(file_name)
    if kind is None:
        raise HTTPException(
            status_code=415,
            detail="Upload a Garmin Connect export (.zip), or a .fit or .gpx activity file.",
        )

    if await asyncio.to_thread(_active_job, db, athlete_id):
        raise HTTPException(status_code=409, detail="An import is already running. Wait for it to finish.")

    await asyncio.to_thread(history_import.sweep_orphan_uploads)
    job_id = str(uuid.uuid4())
    dest = history_import.upload_dir() / f"{job_id}.upload"
    try:
        size = await history_import.save_upload_stream(
            request.stream(), dest, settings.HISTORY_IMPORT_MAX_UPLOAD_BYTES
        )
    except history_import.ImportRejected:
        raise HTTPException(status_code=413, detail=f"File too large (max {_max_mb()} MB).")

    def _head() -> bytes:
        with open(dest, "rb") as f:
            return f.read(4096)

    if size == 0 or not history_import.content_matches_kind(await asyncio.to_thread(_head), kind):
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=415, detail=f"This doesn't look like a valid .{kind} file.")

    row = {
        "id": job_id,
        "athlete_id": athlete_id,
        "status": "queued",
        "file_name": file_name,
        "file_kind": kind,
        "file_bytes": size,
    }
    try:
        res = await asyncio.to_thread(lambda: db.table(history_import.JOB_TABLE).insert(row).execute())
    except Exception as exc:
        dest.unlink(missing_ok=True)
        if _is_unique_violation(exc):
            raise HTTPException(status_code=409, detail="An import is already running. Wait for it to finish.")
        logger.error("history import: couldn't create job athlete=%s", athlete_id, exc_info=True)
        raise HTTPException(status_code=500, detail="Couldn't start the import. Try again.")

    spawn_background(
        history_import.run_import_job(job_id, athlete_id, dest, kind, db, display_name=file_name),
        name="history_import",
    )
    created = dict((getattr(res, "data", None) or [row])[0])
    created.pop("athlete_id", None)
    return created


@router.get("")
async def list_imports(athlete_id: str = Depends(get_current_athlete), db=Depends(get_admin_db)):
    """The athlete's most recent import jobs, newest first."""
    _require_enabled()

    def _load() -> list[dict]:
        res = (
            db.table(history_import.JOB_TABLE)
            .select(_JOB_COLUMNS)
            .eq("athlete_id", athlete_id)
            .order("created_at", desc=True)
            .limit(_RECENT_JOBS)
            .execute()
        )
        return [history_import.expire_if_stale(db, j) for j in (getattr(res, "data", None) or [])]

    return {"jobs": await asyncio.to_thread(_load), "max_upload_bytes": settings.HISTORY_IMPORT_MAX_UPLOAD_BYTES}


@router.get("/{job_id}")
async def get_import(
    job_id: str = Path(..., pattern=_UUID_PATTERN),
    athlete_id: str = Depends(get_current_athlete),
    db=Depends(get_admin_db),
):
    _require_enabled()

    def _load() -> dict | None:
        res = (
            db.table(history_import.JOB_TABLE)
            .select(_JOB_COLUMNS)
            .eq("id", job_id)
            .eq("athlete_id", athlete_id)
            .maybe_single()
            .execute()
        )
        job = getattr(res, "data", None)
        return history_import.expire_if_stale(db, job) if isinstance(job, dict) else None

    job = await asyncio.to_thread(_load)
    if job is None:
        raise HTTPException(status_code=404, detail="Import not found.")
    return job
