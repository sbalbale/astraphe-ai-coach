"""
History import from files: a Garmin Connect data export ZIP, or single FIT / GPX files.

The official Garmin Connect Developer Program (Starter tier) is push-only: it sends new
activities as they happen but no history. Users bring their past training in through
Garmin's "Export your data" archive (Account settings → Data management), or any FIT / GPX
file their device or app wrote.

What is imported
----------------
Activities only. In a Garmin export the recorded activities are the original device FIT
files under ``DI_CONNECT/DI-Connect-Uploaded-Files/UploadedFiles_*.zip`` (a ZIP inside the
ZIP). The export's JSON (sleep, HRV, daily summaries under ``DI-Connect-Wellness`` /
``DI-Connect-Aggregator``) has no published format and its layout has changed between
exports, so it is ignored: guessing at health metrics would store wrong data.

Every FIT file is parsed with the same reader the Garmin sync uses (``garmin._parse_fit``)
and stored through ``process_and_save_workout`` with ``source = 'file_import'``, which ranks
below every connected provider (``processing.SOURCE_PRIORITY``): an import never overwrites a
synced workout.

Dedupe: an activity starting within ``DEDUPE_TOLERANCE_S`` of any stored workout (other than
a heart-rate detection, which a recorded workout replaces) is skipped, so re-importing the
same export, or an export overlapping a connected provider, adds nothing twice. Should the
save still fuzzy-match an existing workout (``_find_or_create_canonical_workout_sync``), it is
counted as a duplicate and its streams and laps are left alone.

Hostile archives
----------------
Like ``file_parser``'s XLSX / DOCX checks, the archive is bounded before anything is read:
entry count, per-file size, total bytes read, compression ratio, one level of nested ZIP,
and member names that are absolute or climb out (``..``) are skipped. Nothing is extracted
under a member's own name: members are read into memory (activity files) or copied to a
``mkstemp`` file (a nested ZIP), so a hostile name can't write anywhere.

The upload is deleted when the job ends, whatever the outcome.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import os
import re
import tempfile
import time
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from app.config import settings

logger = logging.getLogger(__name__)

SOURCE = "file_import"

# --- limits -------------------------------------------------------------------------------
# A Garmin export of ~10 years of daily training is a few thousand activity files.
MAX_ARCHIVE_ENTRIES = 50_000
MAX_ACTIVITY_FILES = 20_000
# One activity file: FIT has the Garmin sync's download cap; GPX (XML, parsed in this
# process) a lower one, since its parse costs far more memory per byte.
MAX_ACTIVITY_FILE_BYTES = 64 * 1024 * 1024
MAX_GPX_FILE_BYTES = 16 * 1024 * 1024
# A nested ZIP (Garmin's UploadedFiles_*.zip parts) copied to disk to be opened.
MAX_NESTED_ZIP_BYTES = 1024 * 1024 * 1024
# Everything read out of the archive(s), nested ZIP copies included.
MAX_TOTAL_UNCOMPRESSED_BYTES = 4 * 1024 * 1024 * 1024
# FIT compresses ~2-5x, GPX (XML) ~10-20x; past this a member is a zip bomb.
MAX_COMPRESSION_RATIO = 100
# The ratio check only matters once a member is big enough to hurt.
_RATIO_CHECK_MIN_BYTES = 1024 * 1024
MAX_NESTING = 1
# Two activities starting this close together are the same session.
DEDUPE_TOLERANCE_S = 120
# A queued / processing job not updated for this long died with its process.
JOB_STALE_AFTER = timedelta(minutes=30)
# Uploads left behind by a process that died mid-job.
_ORPHAN_UPLOAD_AGE_S = 6 * 3600
# Imports are I/O and CPU heavy: at most this many run at once per process.
MAX_CONCURRENT_JOBS = 2
_PROGRESS_EVERY_FILES = 25
_PROGRESS_EVERY_S = 5.0
_HEARTBEAT_S = 60.0

JOB_TABLE = "history_import_jobs"
ACTIVE_STATUSES = ("queued", "processing")
STALE_ERROR = "The import was interrupted. Upload the file again."


class ImportRejected(ValueError):
    """The upload isn't something we can import (wrong type, corrupt, over the limits)."""


class ArchiveLimitExceeded(ImportRejected):
    """The archive is over a whole-archive limit: stop the job."""


# --- file type ---------------------------------------------------------------------------

def kind_from_name(name: str) -> str | None:
    """``zip`` / ``fit`` / ``gpx`` from a file name, or None for anything else."""
    base = name.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if not base or base.startswith("._"):  # macOS resource forks
        return None
    for ext, kind in ((".zip", "zip"), (".fit", "fit"), (".gpx", "gpx")):
        if base.endswith(ext):
            return kind
    return None


def content_matches_kind(head: bytes, kind: str) -> bool:
    """The first bytes of a file look like ``kind`` (a renamed file isn't imported)."""
    if kind == "zip":
        return head[:4] in (b"PK\x03\x04", b"PK\x05\x06")
    if kind == "fit":
        # header_size(1) protocol(1) profile(2) data_size(4) then ".FIT".
        return len(head) >= 12 and head[8:12] == b".FIT"
    if kind == "gpx":
        return b"<gpx" in head[:4096]
    return False


def safe_member_name(name: str) -> bool:
    """A ZIP member name that is relative and doesn't climb out of the archive."""
    if not name or "\x00" in name:
        return False
    n = name.replace("\\", "/")
    if n.startswith("/") or re.match(r"^[A-Za-z]:", n):
        return False
    parts = n.split("/")
    if "__MACOSX" in parts:
        return False
    return ".." not in parts


# --- archive walking ---------------------------------------------------------------------

@dataclass
class ArchiveBudget:
    """What has been read so far, against the whole-archive limits."""

    entries: int = 0
    bytes_read: int = 0
    activity_files: int = 0
    skipped: int = 0  # unsafe names, oversized / bomb-like members, unreadable entries
    found: int = 0  # activity files seen (nested ZIPs add theirs once opened)
    unopened_parts: int = 0  # nested ZIPs not opened yet: ``found`` will still grow

    def charge_entries(self, n: int) -> None:
        self.entries += n
        if self.entries > MAX_ARCHIVE_ENTRIES:
            raise ArchiveLimitExceeded(f"The archive has more than {MAX_ARCHIVE_ENTRIES} files.")

    def charge_bytes(self, n: int) -> None:
        if self.bytes_read + n > MAX_TOTAL_UNCOMPRESSED_BYTES:
            raise ArchiveLimitExceeded("The archive expands too large to import.")
        self.bytes_read += n


def file_limit(kind: str) -> int:
    return MAX_GPX_FILE_BYTES if kind == "gpx" else MAX_ACTIVITY_FILE_BYTES


def _member_size_ok(info: zipfile.ZipInfo, limit: int) -> bool:
    if info.file_size > limit:
        return False
    if (
        info.file_size >= _RATIO_CHECK_MIN_BYTES
        and info.file_size > MAX_COMPRESSION_RATIO * max(1, info.compress_size)
    ):
        return False
    return True


def _read_member(zf: zipfile.ZipFile, info: zipfile.ZipInfo, budget: ArchiveBudget, limit: int) -> bytes | None:
    if not _member_size_ok(info, limit):
        return None
    budget.charge_bytes(info.file_size)
    try:
        with zf.open(info) as f:
            # Read past the declared size by one byte: a member whose header lies is refused.
            data = f.read(limit + 1)
    except Exception as exc:  # noqa: BLE001 - corrupt / encrypted / unsupported compression
        logger.info("history import: unreadable member %r: %r", info.filename, exc)
        return None
    if len(data) > limit or len(data) != info.file_size:
        return None
    return data


def _copy_member_to_tmp(
    zf: zipfile.ZipFile, info: zipfile.ZipInfo, budget: ArchiveBudget, tmp_dir: Path
) -> Path | None:
    if not _member_size_ok(info, MAX_NESTED_ZIP_BYTES):
        return None
    budget.charge_bytes(info.file_size)
    fd, name = tempfile.mkstemp(prefix="nested-", suffix=".zip", dir=tmp_dir)
    path = Path(name)
    written = 0
    try:
        with os.fdopen(fd, "wb") as out, zf.open(info) as src:
            while True:
                chunk = src.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > info.file_size or written > MAX_NESTED_ZIP_BYTES:
                    raise ValueError("member larger than declared")
                out.write(chunk)
    except Exception as exc:  # noqa: BLE001
        logger.info("history import: unreadable nested zip %r: %r", info.filename, exc)
        path.unlink(missing_ok=True)
        return None
    return path


def iter_activity_files(
    path: Path, kind: str, budget: ArchiveBudget, tmp_dir: Path, display_name: str = "upload"
) -> Iterator[tuple[str, str, bytes]]:
    """``(name, kind, bytes)`` for every FIT / GPX file in the upload, lazily.

    Raises ``ImportRejected`` for an upload that can't be read at all and
    ``ArchiveLimitExceeded`` once a whole-archive limit is passed. Per-file problems
    (unsafe name, oversized, unreadable) skip that file and count in ``budget.skipped``.
    """
    if kind in ("fit", "gpx"):
        if path.stat().st_size > file_limit(kind):
            raise ImportRejected("The file is too large to be an activity.")
        budget.found += 1
        budget.charge_bytes(path.stat().st_size)
        budget.activity_files += 1
        yield display_name, kind, path.read_bytes()
        return
    if kind != "zip":
        raise ImportRejected("Unsupported file type.")
    yield from _iter_zip(path, budget, tmp_dir, depth=0)


def _iter_zip(path: Path, budget: ArchiveBudget, tmp_dir: Path, depth: int) -> Iterator[tuple[str, str, bytes]]:
    try:
        zf = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError) as exc:
        raise ImportRejected("The ZIP file is damaged or isn't a ZIP.") from exc
    with zf:
        infos = zf.infolist()
        budget.charge_entries(len(infos))
        members: list[tuple[zipfile.ZipInfo, str]] = []
        for info in infos:
            if info.is_dir():
                continue
            member_kind = kind_from_name(info.filename)
            if member_kind is None:
                continue  # JSON, CSV, images...: not imported
            if not safe_member_name(info.filename):
                budget.skipped += 1
                continue
            members.append((info, member_kind))
        budget.found += sum(1 for _i, k in members if k != "zip")
        if depth < MAX_NESTING:
            budget.unopened_parts += sum(1 for _i, k in members if k == "zip")

        for info, member_kind in members:
            if member_kind == "zip":
                if depth >= MAX_NESTING:
                    budget.skipped += 1
                    continue
                budget.unopened_parts -= 1
                nested = _copy_member_to_tmp(zf, info, budget, tmp_dir)
                if nested is None:
                    budget.skipped += 1
                    continue
                try:
                    yield from _iter_zip(nested, budget, tmp_dir, depth + 1)
                except ArchiveLimitExceeded:
                    raise
                except ImportRejected:
                    budget.skipped += 1  # a damaged part: the rest of the export still imports
                finally:
                    nested.unlink(missing_ok=True)
                continue
            if budget.activity_files >= MAX_ACTIVITY_FILES:
                raise ArchiveLimitExceeded(f"The archive has more than {MAX_ACTIVITY_FILES} activity files.")
            data = _read_member(zf, info, budget, file_limit(member_kind))
            if data is None:
                budget.skipped += 1
                continue
            budget.activity_files += 1
            yield info.filename, member_kind, data


# --- parsing -----------------------------------------------------------------------------

@dataclass
class ParsedActivity:
    payload: Any  # WorkoutPayload
    streams: dict[str, list] = field(default_factory=dict)
    laps: list[dict[str, Any]] = field(default_factory=list)


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _finite(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _int_or_none(value: Any) -> int | None:
    f = _finite(value)
    return None if f is None else int(round(f))


def fit_sport(sport: Any, sub_sport: Any) -> str:
    """A FIT session's sport / sub_sport as a workouts.sport value."""
    from app.services.processing import normalize_sport

    s = str(sport or "").lower()
    sub = str(sub_sport or "").lower()
    if s == "training" or s == "fitness_equipment":
        if sub in ("strength_training",):
            return "strength"
        if sub in ("yoga", "pilates", "flexibility_training", "breathing"):
            return "mobility"
        if sub == "indoor_rowing":
            return "row"
        if sub == "indoor_cycling":
            return "bike"
        if sub in ("treadmill", "indoor_running"):
            return "run"
        return "strength" if s == "training" else "other"
    return normalize_sport(s)


def _content_id(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:32]


def _payload(**kwargs: Any) -> Any:
    from app.models.workout import WorkoutPayload

    return WorkoutPayload(source=SOURCE, **kwargs)


def parse_fit_activities(data: bytes, name: str = "") -> list[ParsedActivity]:
    """The workouts in one FIT file: one per session (a multisport file has a session per
    leg; transitions are dropped). Non-activity FIT files (courses, settings, monitoring)
    give none."""
    from app.services import garmin

    parsed = garmin._parse_fit(data, name or None)
    if not parsed:
        raise ValueError("unreadable FIT file")  # counted as failed, not "not an activity"
    file_type = parsed.get("file_type")
    if file_type is not None and str(file_type).lower() != "activity":
        return []
    timestamps = parsed.get("timestamps") or []
    sessions = [
        s for s in (parsed.get("sessions") or [])
        if str(s.get("sport") or "").lower() != "transition" and isinstance(s.get("start"), datetime)
    ]
    digest = _content_id(data)

    if not sessions:
        if len(timestamps) < 2:
            return []
        start, end = _utc(timestamps[0]), _utc(timestamps[-1])
        streams, laps = garmin.fit_streams_and_laps(parsed, 0, len(timestamps))
        dist = next((d for d in reversed(parsed.get("distance") or []) if d is not None), None)
        return [ParsedActivity(
            payload=_payload(
                external_id=digest, sport="other", started_at=start, ended_at=end,
                duration_seconds=int((end - start).total_seconds()), distance_m=_finite(dist),
            ),
            streams=streams, laps=laps,
        )]

    out: list[ParsedActivity] = []
    multi = len(sessions) > 1
    for idx, s in enumerate(sessions):
        start = _utc(s["start"])
        elapsed = _finite(s.get("elapsed")) or _finite(s.get("timer"))
        if multi:
            lo, hi = garmin.multisport_leg_window(parsed, start, int(elapsed or 0))
        else:
            lo, hi = 0, len(timestamps)
        streams, laps = garmin.fit_streams_and_laps(parsed, lo, hi) if hi > lo else ({}, [])
        if elapsed is None and streams.get("time"):
            elapsed = float(streams["time"][-1])
        duration = int(round(elapsed)) if elapsed else None
        sport = fit_sport(s.get("sport"), s.get("sub_sport"))
        pace = garmin._avg_pace_sec_km_from_speed(s.get("avg_speed")) if sport == "run" else None
        out.append(ParsedActivity(
            payload=_payload(
                external_id=f"{digest}:{idx}" if multi else digest,
                sport=sport,
                started_at=start,
                ended_at=start + timedelta(seconds=duration) if duration else None,
                duration_seconds=duration,
                distance_m=_finite(s.get("distance")),
                elevation_gain_m=_finite(s.get("ascent")),
                calories=_finite(s.get("calories")),
                avg_power_w=_int_or_none(s.get("avg_power")),
                norm_power_w=_int_or_none(s.get("norm_power")),
                avg_hr=_int_or_none(s.get("avg_hr")),
                max_hr=_int_or_none(s.get("max_hr")),
                avg_pace_sec_km=pace,
            ),
            streams=streams, laps=laps,
        ))
    return out


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _parse_time(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        return _utc(datetime.fromisoformat(text.strip().replace("Z", "+00:00")))
    except ValueError:
        return None


def _haversine_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6_371_000.0 * math.asin(min(1.0, math.sqrt(h)))


def parse_gpx_activities(data: bytes, name: str = "") -> list[ParsedActivity]:
    """The workout in a GPX file: its first track's timed points as streams. DTDs and
    entities are refused (defusedxml), so a hostile XML file can't expand or read files;
    the file is parsed incrementally and each point dropped once read, so memory stays
    proportional to the points kept, not to the XML tree."""
    import io

    import defusedxml.ElementTree as DET

    title = None
    gpx_type = None
    points: list[tuple[datetime, float, float, float | None, int | None, int | None]] = []
    stack: list[str] = []
    trk_seen = False
    trk_done = False
    try:
        for event, el in DET.iterparse(io.BytesIO(data), events=("start", "end"), forbid_dtd=True):
            tag = _local(el.tag)
            if event == "start":
                if not stack and tag != "gpx":
                    return []
                stack.append(tag)
                if tag == "trk" and not trk_seen:
                    trk_seen = True
                continue
            stack.pop()
            in_first_trk = trk_seen and not trk_done
            if tag == "trk" and in_first_trk:
                trk_done = True
            elif in_first_trk and stack and stack[-1] == "trk" and tag in ("name", "type") and el.text:
                if tag == "name":
                    title = el.text.strip()[:200] or None
                else:
                    gpx_type = el.text.strip()[:64]
            elif tag == "trkpt" and in_first_trk:
                point = _gpx_point(el)
                if point is not None:
                    points.append(point)
                el.clear()
            elif tag in ("trkseg", "trk") and stack:
                el.clear()
    except Exception as exc:  # noqa: BLE001 - malformed / forbidden XML
        logger.info("history import: unreadable GPX %r: %r", name, exc)
        raise ValueError("unreadable GPX file") from exc
    if not trk_seen:
        return []
    points.sort(key=lambda p: p[0])
    if len(points) < 2:
        return []

    t0 = points[0][0]
    time_s: list[int] = []
    latlng: list[list[float]] = []
    altitude: list[float | None] = []
    heartrate: list[int | None] = []
    cadence: list[int | None] = []
    distance: list[float] = []
    velocity: list[float | None] = []
    total = 0.0
    gain = 0.0
    prev = None
    for ts, lat, lon, ele, hr, cad in points:
        t = int((ts - t0).total_seconds())
        if prev is not None:
            step = _haversine_m((prev[1], prev[2]), (lat, lon))
            total += step
            dt = (ts - prev[0]).total_seconds()
            velocity.append(step / dt if dt > 0 else None)
            if ele is not None and prev[3] is not None and ele > prev[3]:
                gain += ele - prev[3]
        else:
            velocity.append(None)
        time_s.append(t)
        latlng.append([lat, lon])
        altitude.append(ele)
        heartrate.append(hr if hr is not None and 20 <= hr <= 260 else None)
        cadence.append(cad)
        distance.append(total)
        prev = (ts, lat, lon, ele)

    streams: dict[str, list] = {"time": time_s, "latlng": latlng, "distance": distance}
    for key, series in (("altitude", altitude), ("heartrate", heartrate), ("cadence", cadence), ("velocity_smooth", velocity)):
        if any(v is not None for v in series):
            streams[key] = series

    hrs = [h for h in heartrate if h is not None]
    end = points[-1][0]
    duration = int((end - t0).total_seconds())
    from app.services.processing import normalize_sport

    sport = normalize_sport(gpx_type or "")
    avg_speed = total / duration if duration > 0 else None
    return [ParsedActivity(
        payload=_payload(
            external_id=_content_id(data),
            sport=sport,
            started_at=t0,
            ended_at=end,
            duration_seconds=duration,
            distance_m=round(total, 1),
            elevation_gain_m=round(gain, 1) if any(a is not None for a in altitude) else None,
            avg_hr=int(round(sum(hrs) / len(hrs))) if hrs else None,
            max_hr=max(hrs) if hrs else None,
            avg_pace_sec_km=int(round(1000 / avg_speed)) if sport == "run" and avg_speed else None,
            title=title,
        ),
        streams=streams,
    )]


def _gpx_point(pt: Any) -> tuple[datetime, float, float, float | None, int | None, int | None] | None:
    lat, lon = _finite(pt.get("lat")), _finite(pt.get("lon"))
    if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    ts = ele = hr = cad = None
    for child in pt.iter():
        tag = _local(child.tag)
        if tag == "time":
            ts = _parse_time(child.text)
        elif tag == "ele":
            ele = _finite(child.text)
        elif tag == "hr":
            hr = _int_or_none(child.text)
        elif tag == "cad":
            cad = _int_or_none(child.text)
    if ts is None:
        return None
    return (ts, lat, lon, ele, hr, cad)


def parse_activity_file(name: str, kind: str, data: bytes) -> list[ParsedActivity]:
    if kind == "fit":
        return parse_fit_activities(data, name)
    if kind == "gpx":
        return parse_gpx_activities(data, name)
    return []


# --- storage -----------------------------------------------------------------------------

def has_workout_near(db: Any, athlete_id: str, start: datetime) -> bool:
    """A stored workout (not a heart-rate detection) starts within DEDUPE_TOLERANCE_S."""
    from app.services.processing import HR_DETECTED_SOURCE

    start = _utc(start)
    lo = (start - timedelta(seconds=DEDUPE_TOLERANCE_S)).isoformat()
    hi = (start + timedelta(seconds=DEDUPE_TOLERANCE_S)).isoformat()
    res = (
        db.table("workouts")
        .select("id")
        .eq("athlete_id", athlete_id)
        .neq("source", HR_DETECTED_SOURCE)
        .gte("started_at", lo)
        .lte("started_at", hi)
        .limit(1)
        .execute()
    )
    data = getattr(res, "data", None)
    return isinstance(data, list) and len(data) > 0


async def store_activity(db: Any, athlete_id: str, act: ParsedActivity, *, check_near: bool = True) -> str:
    """Save one parsed activity. Returns ``imported`` or ``duplicate``. ``check_near=False``
    skips the start-time dedupe (the file's first leg was already checked)."""
    from app.services import garmin
    from app.services.processing import process_and_save_workout

    payload = act.payload
    if check_near and await asyncio.to_thread(has_workout_near, db, athlete_id, payload.start_time):
        return "duplicate"
    outcome: dict[str, Any] = {}
    workout_id = await process_and_save_workout(
        payload, athlete_id, db, skip_tss_recalc=True, skip_daily_strain_refresh=True, outcome=outcome,
    )
    if not outcome.get("created", True):
        # Merged into an existing workout by the fuzzy match: that workout keeps its own
        # streams and laps (and its provider outranks this import for every field).
        return "duplicate"
    if act.streams:
        saved = await asyncio.to_thread(garmin._upsert_activity_streams, db, workout_id, athlete_id, act.streams, SOURCE)
        if saved:
            await asyncio.to_thread(
                lambda: garmin._update_workout_hr_zones_from_streams(
                    db, workout_id, athlete_id, act.streams,
                    duration_seconds=payload.duration_seconds, sport=payload.workout_type,
                )
            )
    if act.laps:
        await asyncio.to_thread(garmin._persist_activity_laps, db, workout_id, athlete_id, act.laps, SOURCE)
    return "imported"


async def recompute_after_import(db: Any, athlete_id: str) -> None:
    """Score the new workouts and rebuild the PMC, day strain and cached coach context."""
    from app.services.ai_coach import invalidate_context_cache
    from app.services.processing import (
        recalculate_tss_history,
        recompute_workout_tss_for_athlete,
        refresh_all_daily_strain_sync,
    )

    await recompute_workout_tss_for_athlete(athlete_id, db)
    await asyncio.to_thread(recalculate_tss_history, athlete_id, db)
    await asyncio.to_thread(refresh_all_daily_strain_sync, db, athlete_id)
    invalidate_context_cache(athlete_id)


# --- jobs --------------------------------------------------------------------------------

def upload_dir() -> Path:
    base = settings.HISTORY_IMPORT_TMP_DIR or os.path.join(tempfile.gettempdir(), "astraphe-history-import")
    path = Path(base)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def sweep_orphan_uploads(now: float | None = None) -> int:
    """Delete uploads (and nested-ZIP copies) a dead process left behind."""
    now = time.time() if now is None else now
    removed = 0
    try:
        entries = list(upload_dir().iterdir())
    except OSError:
        return 0
    for p in entries:
        try:
            if p.is_file() and now - p.stat().st_mtime > _ORPHAN_UPLOAD_AGE_S:
                p.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return _utc(value)
    if isinstance(value, str):
        try:
            return _utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
        except ValueError:
            return None
    return None


def is_stale(job: dict[str, Any], now: datetime | None = None) -> bool:
    if job.get("status") not in ACTIVE_STATUSES:
        return False
    now = now or datetime.now(timezone.utc)
    updated = _parse_ts(job.get("updated_at")) or _parse_ts(job.get("created_at"))
    return updated is None or now - updated > JOB_STALE_AFTER


def expire_if_stale(db: Any, job: dict[str, Any]) -> dict[str, Any]:
    """A job its process abandoned, marked failed (in the row and the returned copy)."""
    if not is_stale(job):
        return job
    update = {"status": "failed", "error": STALE_ERROR, "finished_at": _now_iso(), "updated_at": _now_iso()}
    try:
        db.table(JOB_TABLE).update(update).eq("id", job["id"]).in_("status", list(ACTIVE_STATUSES)).execute()
    except Exception:  # noqa: BLE001 - the returned copy is still right
        logger.warning("history import: couldn't expire stale job %s", job.get("id"), exc_info=True)
    return {**job, **update}


def _update_job(db: Any, job_id: str, fields: dict[str, Any]) -> None:
    db.table(JOB_TABLE).update({**fields, "updated_at": _now_iso()}).eq("id", job_id).execute()


def _job_status(db: Any, job_id: str) -> str | None:
    res = db.table(JOB_TABLE).select("status").eq("id", job_id).maybe_single().execute()
    data = getattr(res, "data", None)
    return data.get("status") if isinstance(data, dict) else None


_semaphore: asyncio.Semaphore | None = None


def _job_semaphore() -> asyncio.Semaphore:
    global _semaphore
    if _semaphore is None:
        _semaphore = asyncio.Semaphore(MAX_CONCURRENT_JOBS)
    return _semaphore


async def _acquire_slot(db: Any, job_id: str) -> None:
    """Wait for a free import slot, touching the job so it doesn't look abandoned."""
    sem = _job_semaphore()
    while True:
        try:
            await asyncio.wait_for(sem.acquire(), timeout=_HEARTBEAT_S)
            return
        except asyncio.TimeoutError:
            await asyncio.to_thread(_update_job, db, job_id, {})


async def _heartbeat(db: Any, job_id: str) -> None:
    """Touch the job while it runs, so a long step (a big nested ZIP, the final recompute)
    doesn't make it look abandoned (``is_stale``)."""
    while True:
        await asyncio.sleep(_HEARTBEAT_S)
        try:
            await asyncio.to_thread(_update_job, db, job_id, {})
        except Exception:  # noqa: BLE001 - the next beat retries
            logger.info("history import: heartbeat failed job=%s", job_id, exc_info=True)


def _next_file(gen: Iterator[tuple[str, str, bytes]]) -> tuple[str, str, bytes] | None:
    return next(gen, None)


async def run_import_job(job_id: str, athlete_id: str, path: Path, kind: str, db: Any, display_name: str = "upload") -> dict[str, Any]:
    """Import every activity in the upload at ``path``, recording progress on the job row.
    The upload is deleted at the end, whatever happens."""
    counts = {
        "files_found": 0,
        "files_processed": 0,
        "workouts_imported": 0,
        "duplicates_skipped": 0,
        "files_skipped": 0,
        "files_failed": 0,
    }
    acquired = False
    beat: asyncio.Task | None = None
    gen: Iterator[tuple[str, str, bytes]] | None = None
    final: dict[str, Any] = {}
    try:
        await _acquire_slot(db, job_id)
        acquired = True
        if await asyncio.to_thread(_job_status, db, job_id) != "queued":
            final = {"status": "failed", "error": STALE_ERROR}
            return final
        await asyncio.to_thread(_update_job, db, job_id, {"status": "processing", "started_at": _now_iso()})
        beat = asyncio.create_task(_heartbeat(db, job_id))

        budget = ArchiveBudget()
        tmp = path.parent
        gen = iter_activity_files(path, kind, budget, tmp, display_name)
        last_progress = time.monotonic()
        error: str | None = None
        not_activities = 0  # FIT files that aren't workouts (courses, settings, monitoring)
        while True:
            try:
                item = await asyncio.to_thread(_next_file, gen)
            except ImportRejected as exc:
                error = str(exc)
                break
            # While nested parts are unopened the total isn't known: report 0 (the app
            # shows an indeterminate bar) rather than a total that grows and pulls it back.
            counts["files_found"] = budget.found if budget.unopened_parts <= 0 else 0
            counts["files_skipped"] = budget.skipped + not_activities
            if item is None:
                break
            name, file_kind, data = item
            try:
                activities = await asyncio.to_thread(parse_activity_file, name, file_kind, data)
                if not activities:
                    not_activities += 1
                    counts["files_skipped"] += 1
                # Dedupe a file once, on its first workout: a multisport file's later legs
                # start minutes after the first, within the tolerance of the leg just saved.
                if activities and await asyncio.to_thread(
                    has_workout_near, db, athlete_id, activities[0].payload.start_time
                ):
                    counts["duplicates_skipped"] += len(activities)
                    activities = []
                for act in activities:
                    result = await store_activity(db, athlete_id, act, check_near=False)
                    counts["workouts_imported" if result == "imported" else "duplicates_skipped"] += 1
            except Exception:  # noqa: BLE001 - one bad file mustn't stop the rest
                counts["files_failed"] += 1
                logger.warning("history import: file failed job=%s", job_id, exc_info=True)
            del data
            counts["files_processed"] += 1
            if (
                counts["files_processed"] % _PROGRESS_EVERY_FILES == 0
                or time.monotonic() - last_progress >= _PROGRESS_EVERY_S
            ):
                await asyncio.to_thread(_update_job, db, job_id, dict(counts))
                last_progress = time.monotonic()

        counts["files_found"] = max(budget.found, counts["files_processed"])
        if counts["workouts_imported"]:
            try:
                await recompute_after_import(db, athlete_id)
            except Exception:  # noqa: BLE001 - the workouts are saved; the next sync rescores
                logger.warning("history import: recompute failed job=%s", job_id, exc_info=True)

        if error is not None:
            final = {"status": "failed", "error": error}
        elif counts["files_processed"] == 0 and budget.skipped:
            final = {"status": "failed", "error": "The activity files in the upload couldn't be read (damaged, too large or unsafe)."}
        elif counts["files_processed"] == 0:
            final = {"status": "failed", "error": "No FIT or GPX activity files were found in the upload."}
        else:
            final = {"status": "completed", "error": None}
        return {**final, **counts}
    except asyncio.CancelledError:
        final = {"status": "failed", "error": STALE_ERROR}
        raise
    except Exception:  # noqa: BLE001
        logger.error("history import: job %s failed", job_id, exc_info=True)
        final = {"status": "failed", "error": "The import failed unexpectedly. Try again later."}
        return {**final, **counts}
    finally:
        if beat is not None:
            beat.cancel()
        if gen is not None:
            try:
                gen.close()  # runs the nested-ZIP cleanup of a half-read archive
            except Exception:  # noqa: BLE001
                pass
        _delete_upload(path)
        if acquired:
            _job_semaphore().release()
        if final:
            try:
                await asyncio.to_thread(
                    _update_job, db, job_id, {**counts, **final, "finished_at": _now_iso()}
                )
            except Exception:  # noqa: BLE001
                logger.warning("history import: couldn't record the end of job %s", job_id, exc_info=True)


def _delete_upload(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.warning("history import: couldn't delete upload %s", path, exc_info=True)


async def save_upload_stream(chunks: Any, dest: Path, max_bytes: int) -> int:
    """Write an async byte stream (``request.stream()``) to ``dest`` (created 0600),
    refusing more than ``max_bytes``. ``dest`` is removed on any failure."""
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    out = os.fdopen(fd, "wb")
    written = 0
    pending: list[bytes] = []
    pending_len = 0
    try:
        async for chunk in chunks:
            if not chunk:
                continue
            written += len(chunk)
            if written > max_bytes:
                raise ImportRejected("too large")
            pending.append(chunk)
            pending_len += len(chunk)
            if pending_len >= 1024 * 1024:
                await asyncio.to_thread(out.write, b"".join(pending))
                pending, pending_len = [], 0
        if pending:
            await asyncio.to_thread(out.write, b"".join(pending))
        await asyncio.to_thread(out.close)
    except BaseException:
        out.close()
        dest.unlink(missing_ok=True)
        raise
    return written


__all__ = [
    "SOURCE",
    "ImportRejected",
    "ArchiveLimitExceeded",
    "ArchiveBudget",
    "kind_from_name",
    "content_matches_kind",
    "safe_member_name",
    "iter_activity_files",
    "parse_fit_activities",
    "parse_gpx_activities",
    "store_activity",
    "run_import_job",
    "save_upload_stream",
    "sweep_orphan_uploads",
    "expire_if_stale",
    "upload_dir",
]
