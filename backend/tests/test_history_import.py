"""History import (services/history_import.py, routers/imports.py)."""
from __future__ import annotations

import asyncio
import io
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.dependencies import get_admin_db, get_current_athlete
from app.main import app
from app.services import garmin as garmin_service
from app.services import history_import as hi
from tests.test_garmin import _FakeFitFrame

OCTET = {"Content-Type": "application/octet-stream"}
FIT_HEAD = b"\x0e\x10\x00\x00\x00\x00\x00\x00.FIT"  # header bytes 0-11 of a FIT file

GPX = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="test" xmlns="http://www.topografix.com/GPX/1/1"
     xmlns:gpxtpx="http://www.garmin.com/xmlschemas/TrackPointExtension/v1">
  <trk><name>Morning Run</name><type>running</type><trkseg>
    <trkpt lat="40.0000" lon="-74.0000"><ele>10</ele><time>2026-06-01T10:00:00Z</time>
      <extensions><gpxtpx:TrackPointExtension><gpxtpx:hr>120</gpxtpx:hr></gpxtpx:TrackPointExtension></extensions></trkpt>
    <trkpt lat="40.0010" lon="-74.0000"><ele>12</ele><time>2026-06-01T10:00:30Z</time>
      <extensions><gpxtpx:TrackPointExtension><gpxtpx:hr>140</gpxtpx:hr></gpxtpx:TrackPointExtension></extensions></trkpt>
    <trkpt lat="40.0020" lon="-74.0000"><ele>11</ele><time>2026-06-01T10:01:00Z</time></trkpt>
  </trkseg></trk>
</gpx>"""


def _zip(entries: dict[str, bytes], compression=zipfile.ZIP_DEFLATED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _fit_frames(t0: datetime, sport="running", n=10, file_type="activity", sessions=None):
    frames = [_FakeFitFrame("file_id", {"type": file_type})]
    frames += [
        _FakeFitFrame("record", {"timestamp": t0 + timedelta(seconds=i), "heart_rate": 130 + i, "distance": 3.0 * i})
        for i in range(n)
    ]
    for s in sessions if sessions is not None else [
        {"start_time": t0, "total_elapsed_time": float(n - 1), "sport": sport, "total_distance": 27.0,
         "avg_heart_rate": 134.6, "max_heart_rate": 139, "total_calories": 12, "enhanced_avg_speed": 3.0}
    ]:
        frames.append(_FakeFitFrame("session", s))
    return frames


def _reader(frames):
    class _R:
        def __init__(self, *_a, **_k):
            pass

        def __enter__(self):
            return frames

        def __exit__(self, *_a):
            return False

    return _R


# --- names and types -----------------------------------------------------------------------


def test_kind_and_magic():
    assert hi.kind_from_name("export.ZIP") == "zip"
    assert hi.kind_from_name("a/b/123_ACTIVITY.fit") == "fit"
    assert hi.kind_from_name("run.gpx") == "gpx"
    assert hi.kind_from_name("summary.json") is None
    assert hi.kind_from_name("__MACOSX/._x.fit") is None
    assert hi.content_matches_kind(b"PK\x03\x04rest", "zip")
    assert hi.content_matches_kind(FIT_HEAD, "fit")
    assert hi.content_matches_kind(GPX[:200], "gpx")
    assert not hi.content_matches_kind(b"not a zip", "zip")
    assert not hi.content_matches_kind(b"PK\x03\x04", "fit")


@pytest.mark.parametrize(
    "name,ok",
    [
        ("DI_CONNECT/DI-Connect-Uploaded-Files/a.fit", True),
        ("../evil.fit", False),
        ("a/../../evil.fit", False),
        ("/etc/passwd.fit", False),
        ("C:/x.fit", False),
        ("..\\..\\evil.fit", False),
        ("ok\x00.fit", False),
        ("__MACOSX/a.fit", False),
    ],
)
def test_safe_member_name(name, ok):
    assert hi.safe_member_name(name) is ok


# --- archive limits --------------------------------------------------------------------------


def _walk(tmp_path: Path, data: bytes, kind="zip"):
    p = tmp_path / "upload"
    p.write_bytes(data)
    budget = hi.ArchiveBudget()
    out = list(hi.iter_activity_files(p, kind, budget, tmp_path))
    return out, budget


def test_walks_nested_garmin_export_and_skips_unsafe_and_non_activity(tmp_path):
    inner = _zip({"111_ACTIVITY.fit": FIT_HEAD + b"a", "222_ACTIVITY.fit": FIT_HEAD + b"b"})
    outer = _zip({
        "DI_CONNECT/DI-Connect-Uploaded-Files/UploadedFiles_0-_Part1.zip": inner,
        "DI_CONNECT/DI-Connect-Wellness/x_sleepData.json": b"[]",
        "../escape.fit": FIT_HEAD,
        "run.gpx": GPX,
    })
    out, budget = _walk(tmp_path, outer)
    names = sorted(n for n, _k, _d in out)
    assert names == ["111_ACTIVITY.fit", "222_ACTIVITY.fit", "run.gpx"]
    assert budget.skipped == 1  # the ../ entry
    # The nested copy is cleaned up; only the upload is left in the directory.
    assert sorted(p.name for p in tmp_path.iterdir()) == ["upload"]


def test_nesting_deeper_than_one_level_is_skipped(tmp_path):
    deepest = _zip({"x.fit": FIT_HEAD})
    middle = _zip({"deeper.zip": deepest})
    outer = _zip({"middle.zip": middle})
    out, budget = _walk(tmp_path, outer)
    assert out == [] and budget.skipped == 1


def test_zip_bomb_member_is_skipped(tmp_path):
    bomb = b"\0" * (5 * 1024 * 1024)  # compresses ~1000:1
    out, budget = _walk(tmp_path, _zip({"bomb.fit": bomb, "ok.gpx": GPX}))
    assert [n for n, _k, _d in out] == ["ok.gpx"]
    assert budget.skipped == 1


def test_too_many_entries_stops(tmp_path, monkeypatch):
    monkeypatch.setattr(hi, "MAX_ARCHIVE_ENTRIES", 3)
    with pytest.raises(hi.ArchiveLimitExceeded):
        _walk(tmp_path, _zip({f"{i}.json": b"{}" for i in range(5)}))


def test_total_bytes_limit_stops(tmp_path, monkeypatch):
    monkeypatch.setattr(hi, "MAX_TOTAL_UNCOMPRESSED_BYTES", 100)
    with pytest.raises(hi.ArchiveLimitExceeded):
        _walk(tmp_path, _zip({"a.gpx": GPX, "b.gpx": GPX}))


def test_damaged_zip_is_rejected(tmp_path):
    with pytest.raises(hi.ImportRejected):
        _walk(tmp_path, b"PK\x03\x04garbage")


def test_damaged_nested_part_is_skipped_not_fatal(tmp_path):
    outer = _zip({"part1.zip": b"PK\x03\x04broken", "ok.gpx": GPX})
    out, budget = _walk(tmp_path, outer)
    assert [n for n, _k, _d in out] == ["ok.gpx"] and budget.skipped == 1


# --- parsing ---------------------------------------------------------------------------------


def test_parse_fit_single_session():
    t0 = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
    with patch.object(garmin_service.fitdecode, "FitReader", _reader(_fit_frames(t0))):
        acts = hi.parse_fit_activities(b"fit-bytes", "a.fit")
    assert len(acts) == 1
    p = acts[0].payload
    assert p.source == "file_import"
    assert p.workout_type == "run"
    assert p.start_time == t0
    assert p.duration_seconds == 9
    assert p.distance_m == 27.0
    assert p.average_hr == 135 and p.max_hr == 139
    assert p.avg_pace_sec_km == 333
    assert p.external_id and len(p.external_id) == 32
    assert acts[0].streams["heartrate"][0] == 130


def test_parse_fit_multisport_drops_transitions():
    t0 = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
    sessions = [
        {"start_time": t0, "total_elapsed_time": 3.0, "sport": "swimming"},
        {"start_time": t0 + timedelta(seconds=4), "total_elapsed_time": 1.0, "sport": "transition"},
        {"start_time": t0 + timedelta(seconds=5), "total_elapsed_time": 4.0, "sport": "cycling"},
    ]
    with patch.object(garmin_service.fitdecode, "FitReader", _reader(_fit_frames(t0, sessions=sessions))):
        acts = hi.parse_fit_activities(b"tri", "tri.fit")
    assert [a.payload.workout_type for a in acts] == ["swim", "bike"]
    assert acts[0].payload.external_id.endswith(":0") and acts[1].payload.external_id.endswith(":1")
    assert len(acts[1].streams["time"]) == 5


def test_parse_fit_ignores_non_activity_files():
    t0 = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
    with patch.object(garmin_service.fitdecode, "FitReader", _reader(_fit_frames(t0, file_type="monitoring_b"))):
        assert hi.parse_fit_activities(b"x") == []


@pytest.mark.parametrize(
    "sport,sub,expected",
    [("training", "strength_training", "strength"), ("training", "yoga", "mobility"),
     ("fitness_equipment", "indoor_rowing", "row"), ("cycling", None, "bike"), ("walking", None, "other")],
)
def test_fit_sport(sport, sub, expected):
    assert hi.fit_sport(sport, sub) == expected


def test_parse_gpx():
    acts = hi.parse_gpx_activities(GPX, "run.gpx")
    assert len(acts) == 1
    p = acts[0].payload
    assert p.workout_type == "run" and p.title == "Morning Run"
    assert p.duration_seconds == 60
    assert 200 < p.distance_m < 250
    assert p.elevation_gain_m == 2.0
    assert p.average_hr == 130 and p.max_hr == 140
    assert acts[0].streams["latlng"][0] == [40.0, -74.0]
    assert acts[0].streams["heartrate"] == [120, 140, None]


def test_parse_gpx_refuses_entities():
    evil = b"""<?xml version="1.0"?><!DOCTYPE gpx [<!ENTITY x SYSTEM "file:///etc/passwd">]>
<gpx><trk><name>&x;</name></trk></gpx>"""
    with pytest.raises(ValueError):
        hi.parse_gpx_activities(evil)


def test_parse_gpx_not_gpx_and_only_first_track():
    assert hi.parse_gpx_activities(b"<kml><trk/></kml>") == []
    two = GPX.replace(b"</trk>", b"</trk><trk><name>Other</name><trkseg><trkpt lat='1' lon='1'><time>2026-06-02T10:00:00Z</time></trkpt></trkseg></trk>")
    acts = hi.parse_gpx_activities(two)
    assert acts[0].payload.title == "Morning Run" and len(acts[0].streams["time"]) == 3


def test_corrupt_fit_raises_so_it_counts_as_failed():
    with patch.object(garmin_service, "_parse_fit", return_value=None):
        with pytest.raises(ValueError):
            hi.parse_fit_activities(b"x")


def test_gpx_member_over_its_cap_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(hi, "MAX_GPX_FILE_BYTES", 100)
    out, budget = _walk(tmp_path, _zip({"big.gpx": GPX, "a.fit": FIT_HEAD}))
    assert [n for n, _k, _d in out] == ["a.fit"] and budget.skipped == 1


# --- storing ---------------------------------------------------------------------------------


def _payload(start):
    return hi._payload(external_id="abc", sport="run", started_at=start, duration_seconds=600)


def test_store_activity_skips_near_duplicate(monkeypatch):
    monkeypatch.setattr(hi, "has_workout_near", lambda *_a: True)
    save = AsyncMock()
    with patch("app.services.processing.process_and_save_workout", save):
        res = asyncio.run(hi.store_activity(MagicMock(), "ath", hi.ParsedActivity(_payload(datetime.now(timezone.utc)))))
    assert res == "duplicate"
    save.assert_not_called()


def test_store_activity_saves_streams_and_laps(monkeypatch):
    monkeypatch.setattr(hi, "has_workout_near", lambda *_a: False)

    async def _save(payload, athlete_id, db, **kw):
        kw["outcome"]["created"] = True
        assert payload.source == "file_import" and kw["skip_tss_recalc"] is True
        return "w1"

    up = MagicMock(return_value=True)
    zones = MagicMock()
    laps = MagicMock()
    monkeypatch.setattr(garmin_service, "_upsert_activity_streams", up)
    monkeypatch.setattr(garmin_service, "_update_workout_hr_zones_from_streams", zones)
    monkeypatch.setattr(garmin_service, "_persist_activity_laps", laps)
    act = hi.ParsedActivity(_payload(datetime.now(timezone.utc)), streams={"heartrate": [1]}, laps=[{"lap_index": 0}])
    with patch("app.services.processing.process_and_save_workout", _save):
        assert asyncio.run(hi.store_activity(MagicMock(), "ath", act)) == "imported"
    up.assert_called_once()
    zones.assert_called_once()
    laps.assert_called_once()
    # Recorded as the import's, not Garmin's: a Garmin purge must not take them.
    assert up.call_args.args[-1] == "file_import" and laps.call_args.args[-1] == "file_import"


def test_store_activity_fuzzy_merge_leaves_existing_streams(monkeypatch):
    monkeypatch.setattr(hi, "has_workout_near", lambda *_a: False)

    async def _save(payload, athlete_id, db, **kw):
        kw["outcome"]["created"] = False
        return "existing"

    up = MagicMock()
    monkeypatch.setattr(garmin_service, "_upsert_activity_streams", up)
    act = hi.ParsedActivity(_payload(datetime.now(timezone.utc)), streams={"heartrate": [1]})
    with patch("app.services.processing.process_and_save_workout", _save):
        assert asyncio.run(hi.store_activity(MagicMock(), "ath", act)) == "duplicate"
    up.assert_not_called()


def test_has_workout_near_queries_window():
    db = MagicMock()
    q = db.table.return_value.select.return_value.eq.return_value.neq.return_value.gte.return_value.lte.return_value
    q.limit.return_value.execute.return_value = MagicMock(data=[{"id": "w"}])
    start = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
    assert hi.has_workout_near(db, "ath", start) is True
    chain = db.table.return_value.select.return_value.eq.return_value
    chain.neq.assert_called_once_with("source", "hr_detected")
    chain.neq.return_value.gte.assert_called_once_with("started_at", (start - timedelta(seconds=120)).isoformat())


# --- job runner ------------------------------------------------------------------------------


class _JobDb:
    """Records job-row updates; answers the status read with 'queued'."""

    def __init__(self):
        self.updates: list[dict] = []
        self.status = "queued"

    def table(self, name):
        assert name == hi.JOB_TABLE
        return _JobQuery(self)


class _JobQuery:
    def __init__(self, db):
        self.db = db
        self._update = None

    def select(self, *_a):
        return self

    def update(self, fields):
        self._update = fields
        return self

    def eq(self, *_a):
        return self

    def in_(self, *_a):
        return self

    def maybe_single(self):
        return self

    def execute(self):
        if self._update is not None:
            self.db.updates.append(self._update)
            return MagicMock(data=[self._update])
        return MagicMock(data={"status": self.db.status})


def test_run_import_job_counts_and_deletes_upload(tmp_path, monkeypatch):
    upload = tmp_path / "job.upload"
    upload.write_bytes(_zip({"a.gpx": GPX, "b.gpx": GPX.replace(b"10:0", b"11:0"), "c.json": b"{}"}))
    near = iter([False, True])  # a.gpx is new, b.gpx is already stored
    monkeypatch.setattr(hi, "has_workout_near", lambda *_a: next(near))
    store = AsyncMock(return_value="imported")
    monkeypatch.setattr(hi, "store_activity", store)
    recompute = AsyncMock()
    monkeypatch.setattr(hi, "recompute_after_import", recompute)
    db = _JobDb()
    out = asyncio.run(hi.run_import_job("job", "ath", upload, "zip", db))
    assert out["status"] == "completed"
    assert out["workouts_imported"] == 1 and out["duplicates_skipped"] == 1
    assert out["files_found"] == 2 and out["files_processed"] == 2
    assert store.await_count == 1 and store.await_args.kwargs == {"check_near": False}
    assert not upload.exists()
    recompute.assert_awaited_once()
    assert db.updates[0]["status"] == "processing"
    assert db.updates[-1]["status"] == "completed" and db.updates[-1]["finished_at"]


def test_run_import_job_multisport_legs_dedupe_once(tmp_path, monkeypatch):
    upload = tmp_path / "job.upload"
    upload.write_bytes(FIT_HEAD + b"tri")
    t0 = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
    legs = [hi.ParsedActivity(_payload(t0)), hi.ParsedActivity(_payload(t0 + timedelta(seconds=90)))]
    monkeypatch.setattr(hi, "parse_activity_file", lambda *_a: legs)
    near_calls = []
    monkeypatch.setattr(hi, "has_workout_near", lambda *a: near_calls.append(a[2]) or False)
    store = AsyncMock(return_value="imported")
    monkeypatch.setattr(hi, "store_activity", store)
    monkeypatch.setattr(hi, "recompute_after_import", AsyncMock())
    out = asyncio.run(hi.run_import_job("job", "ath", upload, "fit", _JobDb()))
    assert out["workouts_imported"] == 2  # the second leg, 90 s after the first, isn't a "duplicate"
    assert near_calls == [t0]


def test_run_import_job_corrupt_file_counts_failed(tmp_path, monkeypatch):
    upload = tmp_path / "job.upload"
    upload.write_bytes(_zip({"a.fit": FIT_HEAD, "b.gpx": GPX}))
    monkeypatch.setattr(garmin_service, "_parse_fit", lambda *_a: None)
    monkeypatch.setattr(hi, "has_workout_near", lambda *_a: False)
    monkeypatch.setattr(hi, "store_activity", AsyncMock(return_value="imported"))
    monkeypatch.setattr(hi, "recompute_after_import", AsyncMock())
    out = asyncio.run(hi.run_import_job("job", "ath", upload, "zip", _JobDb()))
    assert out["status"] == "completed"
    assert out["files_failed"] == 1 and out["workouts_imported"] == 1


def test_run_import_job_damaged_parts_message(tmp_path):
    upload = tmp_path / "job.upload"
    upload.write_bytes(_zip({"UploadedFiles_0.zip": b"PK\x03\x04broken"}))
    out = asyncio.run(hi.run_import_job("job", "ath", upload, "zip", _JobDb()))
    assert out["status"] == "failed" and "couldn't be read" in out["error"]


def test_files_found_unknown_until_nested_parts_open(tmp_path):
    inner = _zip({"1.fit": FIT_HEAD, "2.fit": FIT_HEAD})
    p = tmp_path / "u"
    p.write_bytes(_zip({"top.gpx": GPX, "part.zip": inner}))
    budget = hi.ArchiveBudget()
    gen = hi.iter_activity_files(p, "zip", budget, tmp_path)
    next(gen)
    assert budget.unopened_parts == 1  # the job reports files_found=0 meanwhile
    rest = list(gen)
    assert len(rest) == 2 and budget.unopened_parts == 0 and budget.found == 3


def test_save_upload_stream_caps_and_cleans_up(tmp_path):
    async def chunks(*parts):
        for c in parts:
            yield c

    dest = tmp_path / "x.upload"
    assert asyncio.run(hi.save_upload_stream(chunks(b"ab", b"", b"cd"), dest, 10)) == 4
    assert dest.read_bytes() == b"abcd"
    big = tmp_path / "y.upload"
    with pytest.raises(hi.ImportRejected):
        asyncio.run(hi.save_upload_stream(chunks(b"x" * 8, b"x" * 8), big, 10))
    assert not big.exists()


def test_run_import_job_fails_cleanly_on_bad_zip(tmp_path, monkeypatch):
    upload = tmp_path / "job.upload"
    upload.write_bytes(b"PK\x03\x04garbage")
    db = _JobDb()
    out = asyncio.run(hi.run_import_job("job", "ath", upload, "zip", db))
    assert out["status"] == "failed" and "ZIP" in out["error"]
    assert not upload.exists()
    assert db.updates[-1]["status"] == "failed"


def test_run_import_job_empty_archive_fails(tmp_path):
    upload = tmp_path / "job.upload"
    upload.write_bytes(_zip({"x.json": b"{}"}))
    out = asyncio.run(hi.run_import_job("job", "ath", upload, "zip", _JobDb()))
    assert out["status"] == "failed" and "No FIT or GPX" in out["error"]
    assert not upload.exists()


def test_run_import_job_aborts_if_job_was_expired(tmp_path):
    upload = tmp_path / "job.upload"
    upload.write_bytes(GPX)
    db = _JobDb()
    db.status = "failed"
    out = asyncio.run(hi.run_import_job("job", "ath", upload, "gpx", db))
    assert out["status"] == "failed"
    assert not upload.exists()


def test_stale_job_detection():
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    fresh = datetime.now(timezone.utc).isoformat()
    assert hi.is_stale({"status": "processing", "updated_at": old})
    assert not hi.is_stale({"status": "processing", "updated_at": fresh})
    assert not hi.is_stale({"status": "completed", "updated_at": old})


def test_sweep_orphan_uploads(tmp_path, monkeypatch):
    monkeypatch.setattr(hi.settings, "HISTORY_IMPORT_TMP_DIR", str(tmp_path))
    (tmp_path / "old.upload").write_bytes(b"x")
    import os
    import time

    os.utime(tmp_path / "old.upload", (time.time() - 7 * 3600,) * 2)
    (tmp_path / "new.upload").write_bytes(b"x")
    assert hi.sweep_orphan_uploads() == 1
    assert [p.name for p in tmp_path.iterdir()] == ["new.upload"]


# --- router (end to end through the FastAPI app) --------------------------------------------


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setattr(hi.settings, "HISTORY_IMPORT_TMP_DIR", str(tmp_path))
    db = MagicMock()
    q = db.table.return_value
    # No active job by default.
    q.select.return_value.eq.return_value.in_.return_value.order.return_value.limit.return_value.execute.return_value = MagicMock(data=[])
    q.insert.return_value.execute.side_effect = lambda: MagicMock(data=[q.insert.call_args[0][0]])
    app.dependency_overrides[get_current_athlete] = lambda: "athlete-1"
    app.dependency_overrides[get_admin_db] = lambda: db
    spawned = []

    def _spawn(coro, **_kw):
        spawned.append(coro)
        coro.close()

    monkeypatch.setattr("app.routers.imports.spawn_background", _spawn)
    try:
        yield TestClient(app), db, spawned, tmp_path
    finally:
        app.dependency_overrides = {}


def test_upload_zip_starts_job(api):
    client, db, spawned, tmp = api
    res = client.post("/v1/imports", params={"filename": "export.zip"}, content=_zip({"a.gpx": GPX}), headers=OCTET)
    assert res.status_code == 202, res.text
    body = res.json()
    assert body["status"] == "queued" and body["file_kind"] == "zip" and body["file_name"] == "export.zip"
    assert "athlete_id" not in body
    row = db.table.return_value.insert.call_args[0][0]
    assert row["athlete_id"] == "athlete-1"
    assert len(spawned) == 1
    assert (tmp / f"{body['id']}.upload").exists()  # handed to the (stubbed) job


def test_upload_rejects_unknown_type(api):
    client, _db, spawned, _tmp = api
    res = client.post("/v1/imports", params={"filename": "notes.txt"}, content=b"hi", headers=OCTET)
    assert res.status_code == 415 and not spawned


def test_upload_rejects_renamed_file(api):
    client, _db, spawned, tmp = api
    res = client.post("/v1/imports", params={"filename": "ride.fit"}, content=b"definitely not fit", headers=OCTET)
    assert res.status_code == 415 and not spawned
    assert list(tmp.iterdir()) == []


def test_upload_strips_path_from_file_name(api):
    client, db, _s, _tmp = api
    res = client.post("/v1/imports", params={"filename": "../../x/ride.gpx"}, content=GPX, headers=OCTET)
    assert res.status_code == 202
    assert db.table.return_value.insert.call_args[0][0]["file_name"] == "ride.gpx"


def test_upload_too_large(api, monkeypatch):
    client, _db, spawned, tmp = api
    monkeypatch.setattr(hi.settings, "HISTORY_IMPORT_MAX_UPLOAD_BYTES", 100)
    res = client.post("/v1/imports", params={"filename": "ride.gpx"}, content=GPX, headers=OCTET)
    assert res.status_code == 413 and not spawned
    assert list(tmp.iterdir()) == []


def test_upload_conflict_when_job_running(api):
    client, db, spawned, _tmp = api
    q = db.table.return_value
    q.select.return_value.eq.return_value.in_.return_value.order.return_value.limit.return_value.execute.return_value = MagicMock(
        data=[{"id": "j", "status": "processing", "updated_at": datetime.now(timezone.utc).isoformat()}]
    )
    res = client.post("/v1/imports", params={"filename": "ride.gpx"}, content=GPX, headers=OCTET)
    assert res.status_code == 409 and not spawned


def test_upload_conflict_on_unique_index_race(api):
    client, db, spawned, tmp = api
    db.table.return_value.insert.return_value.execute.side_effect = Exception('duplicate key value violates unique constraint "history_import_jobs_one_active" (23505)')
    res = client.post("/v1/imports", params={"filename": "ride.gpx"}, content=GPX, headers=OCTET)
    assert res.status_code == 409 and not spawned
    assert list(tmp.iterdir()) == []


def test_upload_disabled(api, monkeypatch):
    client, *_ = api
    monkeypatch.setattr(hi.settings, "HISTORY_IMPORT_ENABLED", False)
    res = client.post("/v1/imports", params={"filename": "ride.gpx"}, content=GPX, headers=OCTET)
    assert res.status_code == 404


def test_get_import_scoped_to_athlete(api):
    client, db, *_ = api
    chain = db.table.return_value.select.return_value.eq.return_value.eq.return_value.maybe_single.return_value
    chain.execute.return_value = MagicMock(data=None)
    res = client.get("/v1/imports/00000000-0000-0000-0000-000000000001")
    assert res.status_code == 404
    eq_calls = [c.args for c in db.table.return_value.select.return_value.eq.call_args_list]
    assert ("id", "00000000-0000-0000-0000-000000000001") in eq_calls
    assert ("athlete_id", "athlete-1") in [c.args for c in db.table.return_value.select.return_value.eq.return_value.eq.call_args_list]


def test_get_import_returns_progress(api):
    client, db, *_ = api
    job = {"id": "00000000-0000-0000-0000-000000000001", "status": "processing", "files_found": 10,
           "files_processed": 4, "updated_at": datetime.now(timezone.utc).isoformat()}
    chain = db.table.return_value.select.return_value.eq.return_value.eq.return_value.maybe_single.return_value
    chain.execute.return_value = MagicMock(data=job)
    res = client.get(f"/v1/imports/{job['id']}")
    assert res.status_code == 200 and res.json()["files_processed"] == 4


def test_list_imports(api):
    client, db, *_ = api
    chain = db.table.return_value.select.return_value.eq.return_value.order.return_value.limit.return_value
    chain.execute.return_value = MagicMock(data=[{"id": "j", "status": "completed"}])
    res = client.get("/v1/imports")
    assert res.status_code == 200
    assert res.json()["jobs"] == [{"id": "j", "status": "completed"}]
    assert res.json()["max_upload_bytes"] == hi.settings.HISTORY_IMPORT_MAX_UPLOAD_BYTES


def test_upload_requires_sign_in(tmp_path, monkeypatch):
    monkeypatch.setattr(hi.settings, "HISTORY_IMPORT_TMP_DIR", str(tmp_path))
    app.dependency_overrides = {}
    res = TestClient(app).post("/v1/imports", params={"filename": "a.gpx"}, content=GPX, headers=OCTET)
    assert res.status_code in (401, 403)
    assert list(tmp_path.iterdir()) == []


def test_get_import_bad_id(api):
    client, *_ = api
    assert client.get("/v1/imports/not-a-uuid").status_code == 422
