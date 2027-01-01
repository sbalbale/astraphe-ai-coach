"""Official Garmin: durable webhook jobs (persist before the 200, dedupe on completion),
write-time permission / connection-generation checks in the ingest, and the activity-file
download budget. Sample values are made up."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from fastapi.testclient import TestClient

from app.dependencies import get_admin_db
from app.main import app
from app.routers import sync as sync_router
from app.services import garmin_official_ingest as ing
from app.services import garmin_official_jobs as jobs
from tests.test_garmin_official_ingest import (  # noqa: F401 - fixtures
    ACTIVITY,
    CALLBACK,
    DAILY,
    HRV,
    _db_with_jobs,
    _db_with_user,
    _FakeRedis,
    _run,
    mock_http,
    stubs,
)
from tests.test_garmin_official_parity import FILE_ENTRY, FILE_URL, FIT, _parsed, _stored

HDR = {"content-type": "application/json"}


def _post(db, body: bytes, monkeypatch, redis=None):
    monkeypatch.setattr(sync_router.settings, "GARMIN_WEBHOOK_PATH_TOKEN", "hook-tok")
    monkeypatch.setattr(jobs, "get_redis", lambda: redis)
    app.dependency_overrides[get_admin_db] = lambda: db
    try:
        return TestClient(app).post("/v1/sync/garmin/webhook/hook-tok", content=body, headers=HDR)
    finally:
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# Persist before acknowledging; dedupe on completion


def test_body_is_stored_before_the_ack_and_a_failed_run_is_retried(monkeypatch, stubs):
    """A run that dies after the 200 (crash, restart) leaves the job, and the body isn't
    marked as seen: the retry loop and Garmin's redelivery can both still process it."""
    redis = _FakeRedis()
    db = _db_with_jobs()
    body = json.dumps({"activities": [ACTIVITY]}).encode()
    monkeypatch.setattr(ing, "process_notification", AsyncMock(side_effect=RuntimeError("replica died")))
    res = _post(db, body, monkeypatch, redis)
    assert res.status_code == 200
    [job] = db.jobs.rows
    assert job["kind"] == "notification" and job["dedupe_key"] == jobs.body_digest(body)
    assert job["payload"]["body"] == {"activities": [ACTIVITY]} and job["payload"]["received_at"]
    assert redis.store == {}  # not remembered as done

    # Garmin redelivers while the job is still queued: acknowledged, not queued twice.
    assert _post(db, body, monkeypatch, redis).status_code == 200
    assert len(db.jobs.rows) == 1

    # The retry loop claims it (lease over) and finishes it.
    monkeypatch.setattr(ing, "process_notification", AsyncMock(return_value={"saved": 1}))
    claimed = {**db.jobs.rows[0], "attempts": 1}
    db.rpc = lambda name, params: SimpleNamespace(execute=lambda: SimpleNamespace(data=[claimed]))
    assert _run(jobs.webhook_jobs_tick(db)) == {"done": 1, "retry": 0, "gave_up": 0, "unknown": 0}
    assert db.jobs.rows == []
    assert f"garmin_webhook_seen:{jobs.body_digest(body)}" in redis.store
    # Now done: a later redelivery is skipped without a new job.
    assert _post(db, body, monkeypatch, redis).status_code == 200
    assert db.jobs.rows == []


def test_webhook_answers_503_when_the_body_cant_be_stored(monkeypatch, stubs):
    db = _db_with_jobs()
    db.jobs.fail = True
    res = _post(db, json.dumps({"activities": [ACTIVITY]}).encode(), monkeypatch)
    assert res.status_code == 503  # Garmin redelivers; nothing acknowledged and lost
    stubs.workout.assert_not_awaited()


def test_only_failed_entries_stay_queued(monkeypatch, stubs):
    db = _db_with_jobs()
    daily_2 = {**DAILY, "summaryId": "x-2", "calendarDate": "2025-12-30"}

    calls = []

    def bio(payload, *a, **k):
        calls.append(payload.date.isoformat())
        if payload.date.isoformat() == "2025-12-30":
            raise RuntimeError("db blip")

    monkeypatch.setattr(ing, "process_and_save_biometrics", bio)
    res = _post(db, json.dumps({"dailies": [DAILY, daily_2], "hrv": [HRV]}).encode(), monkeypatch)
    assert res.status_code == 200
    [job] = db.jobs.rows
    assert job["payload"]["body"] == {"dailies": [daily_2]}  # the rest went in
    assert job["last_error"]


def test_account_event_on_the_data_url_is_run_from_the_job_and_retried(monkeypatch, stubs):
    db = _db_with_jobs()
    seen = []

    async def run_lifecycle(db_, key, entries, received_at=None):
        seen.append((key, entries, bool(received_at)))
        raise RuntimeError("garmin down")

    monkeypatch.setattr(jobs, "run_lifecycle", run_lifecycle)
    body = {"deregistrations": [{"userId": "g-user-1", "userAccessToken": "secret"}], "activities": [ACTIVITY]}
    assert _post(db, json.dumps(body).encode(), monkeypatch).status_code == 200
    assert seen == [("deregistrations", [{"userId": "g-user-1"}], True)]  # token never stored
    [job] = [j for j in db.jobs.rows if j["kind"] == "notification"]
    assert job["payload"]["body"] == {"deregistrations": [{"userId": "g-user-1"}]}  # activities done


def test_body_with_nothing_to_store_is_acknowledged_without_a_job(monkeypatch, stubs):
    db = _db_with_jobs()
    assert _post(db, json.dumps({"epochs": [{"userId": "g"}]}).encode(), monkeypatch).status_code == 200
    assert db.jobs.rows == []


def test_notification_job_gives_up_after_its_attempts():
    db = _db_with_jobs()
    db.jobs.rows.append({"id": "j1", "kind": "notification", "payload": {}, "attempts": 8})
    _, _, max_attempts = jobs._WEBHOOK_RETRY[jobs.KIND_NOTIFICATION]
    job = {**db.jobs.rows[0], "attempts": max_attempts}
    assert jobs._finish_webhook_job_sync(db, job, {"body": {"dailies": [DAILY]}}, None) == "gave_up"
    assert db.jobs.rows == []


# ---------------------------------------------------------------------------
# Blocker 6: permissions and the connection generation at write time


def _user(stubs, **over):
    stubs.users["g-user-1"] = {
        "athlete_id": "ath-1", "access_token": "tok-abc", "auth_method": "oauth2",
        "connection_id": "gen-1", "granted_permissions": None, **over,
    }


def test_withdrawn_permission_skips_the_type_without_fetching_it(stubs, mock_http):
    _user(stubs, granted_permissions=["ACTIVITY_EXPORT"])
    mock_http.routes["https://apis.garmin.com/wellness-api/rest/dailies"] = httpx.Response(200, json=[DAILY])
    stats = _run(ing.process_notification(
        {"activities": [ACTIVITY], "dailies": [{"userId": "g-user-1", "callbackURL": CALLBACK}], "hrv": [HRV]},
        _db_with_user(),
    ))
    assert stats == {"saved": 1, "skipped": 2, "failed": 0}
    assert mock_http.calls == []  # the health ping wasn't fetched
    stubs.bio.assert_not_called()
    stubs.workout.assert_awaited_once()


def test_each_write_rechecks_the_generation_and_the_types_permission(stubs):
    _user(stubs)
    _run(ing.process_notification({"activities": [ACTIVITY], "hrv": [HRV]}, _db_with_user()))
    assert stubs.connection_checks == [
        ("ath-1", "gen-1", "ACTIVITY_EXPORT"),
        ("ath-1", "gen-1", "HEALTH_EXPORT"),
    ]


def test_disconnect_mid_batch_stops_the_rest(stubs):
    """An in-flight batch must not write after the connection is gone (it would repopulate
    data the disconnect just purged)."""
    _user(stubs)
    checks = iter([True, False, False])
    stubs.connected = lambda *a: next(checks)
    daily_2 = {**DAILY, "summaryId": "x-2", "calendarDate": "2025-12-30"}
    stats = _run(ing.process_notification({"activities": [ACTIVITY], "dailies": [DAILY, daily_2]}, _db_with_user()))
    assert stats == {"saved": 1, "skipped": 2, "failed": 0}
    stubs.bio.assert_not_called()
    stubs.hr.assert_not_awaited()


def test_activity_file_is_dropped_when_the_connection_is_gone_before_download(stubs, mock_http):
    _user(stubs)
    mock_http.routes[FILE_URL] = httpx.Response(200, content=FIT)
    stubs.connected = False
    db = _db_with_user()
    _stored(db, {"id": "w-9", "started_at": "2025-12-29T09:20:00+00:00", "duration_seconds": 3, "sport": "bike"})
    stats = _run(ing.process_notification({"activityFiles": [FILE_ENTRY]}, db))
    assert stats["skipped"] == 1
    assert mock_http.calls == []  # never downloaded
    stubs.enqueue.assert_not_awaited()  # and not kept for a retry
    assert stubs.connection_checks == [("ath-1", "gen-1", "ACTIVITY_EXPORT")]


def test_activity_file_is_not_written_when_the_connection_goes_during_download(stubs, mock_http, monkeypatch):
    _user(stubs)
    mock_http.routes[FILE_URL] = httpx.Response(200, content=FIT)
    monkeypatch.setattr(ing.garmin_svc, "_parse_fit", lambda data, aid: _parsed())
    checks = iter([True, False])
    stubs.connected = lambda *a: next(checks)
    db = _db_with_user()
    _stored(db, {"id": "w-9", "started_at": "2025-12-29T09:20:00+00:00", "duration_seconds": 3, "sport": "bike"})
    stats = _run(ing.process_notification({"activityFiles": [FILE_ENTRY]}, db))
    assert stats["skipped"] == 1 and len(mock_http.calls) == 1
    stubs.streams.assert_not_called()
    stubs.laps.assert_not_called()
    stubs.workout.assert_not_awaited()


def test_kept_file_remembers_its_connection_and_is_dropped_after_a_reconnect(stubs, mock_http, monkeypatch):
    _user(stubs)
    db = _db_with_user()
    db.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value = (
        SimpleNamespace(data=[])  # activity not stored yet: the file is kept
    )
    _run(ing.process_notification({"activityFiles": [FILE_ENTRY]}, db))
    stubs.enqueue.assert_awaited_once_with(FILE_ENTRY, connection_id="gen-1")

    # The user reconnected (new generation) before the retry: the old file is dropped
    # without a download.
    _user(stubs, connection_id="gen-2")
    mock_http.routes[FILE_URL] = httpx.Response(200, content=FIT)
    assert _run(ing.retry_activity_file(db, FILE_ENTRY, "gen-1")) == ing.FILE_DROPPED
    # Activities no longer shared: dropped too.
    _user(stubs, granted_permissions=["HEALTH_EXPORT"])
    assert _run(ing.retry_activity_file(db, FILE_ENTRY, "gen-1")) == ing.FILE_DROPPED
    assert mock_http.calls == []


def test_retry_tick_passes_the_kept_connection(monkeypatch):
    jobs._local_queue.clear()
    monkeypatch.setattr(jobs, "get_redis", lambda: None)
    _run(jobs.enqueue_activity_file(FILE_ENTRY, connection_id="gen-7"))
    for key, (due, item) in list(jobs._local_queue.items()):
        jobs._local_queue[key] = (0, item)
    retry = AsyncMock(return_value=ing.FILE_SAVED)
    monkeypatch.setattr(ing, "retry_activity_file", retry)
    assert _run(jobs.activity_file_retry_tick(object())) == 1
    assert retry.await_args.args[1:] == (FILE_ENTRY, "gen-7")
    # A file kept by the previous release (no connection recorded) only matches a legacy row.
    jobs._local_queue["old"] = (0, {"entry": FILE_ENTRY, "first_seen": 0, "attempts": 1})
    _run(jobs.activity_file_retry_tick(object()))
    assert retry.await_args.args[1:] == (FILE_ENTRY, None)
    jobs._local_queue.clear()


# ---------------------------------------------------------------------------
# Activity-file download budget: every request takes a slot


def test_every_file_download_attempt_takes_a_budget_slot(stubs, mock_http, monkeypatch):
    _user(stubs)
    monkeypatch.setattr(ing.garmin_svc, "_parse_fit", lambda data, aid: _parsed())
    slot = AsyncMock(return_value=True)
    monkeypatch.setattr(jobs, "acquire_file_download_slot", slot)
    responses = iter([httpx.Response(503), httpx.Response(503), httpx.Response(200, content=FIT)])
    mock_http.routes[FILE_URL] = None
    mock_http.dynamic = lambda prefix: next(responses)
    db = _db_with_user()
    _stored(db, {"id": "w-9", "started_at": "2025-12-29T09:20:00+00:00", "duration_seconds": 3, "sport": "bike"})
    stats = _run(ing.process_notification({"activityFiles": [FILE_ENTRY]}, db))
    assert stats["saved"] == 1
    assert len(mock_http.calls) == 3
    assert slot.await_count == 3  # one slot per request, retries included


def test_file_retry_stops_when_the_budget_runs_out(stubs, mock_http, monkeypatch):
    _user(stubs)
    slot = AsyncMock(side_effect=[True, False])
    monkeypatch.setattr(jobs, "acquire_file_download_slot", slot)
    mock_http.routes[FILE_URL] = httpx.Response(503)
    db = _db_with_user()
    _stored(db, {"id": "w-9", "started_at": "2025-12-29T09:20:00+00:00", "duration_seconds": 3, "sport": "bike"})
    stats = _run(ing.process_notification({"activityFiles": [FILE_ENTRY]}, db))
    assert stats["skipped"] == 1
    assert len(mock_http.calls) == 1  # the second try had no slot: not sent
    stubs.enqueue.assert_awaited_once_with(FILE_ENTRY, connection_id="gen-1")


# ---------------------------------------------------------------------------
# A write that races a purge undoes itself (checked again right after the write)


def _gone_after_write(stubs, *, newer=False):
    """The connection the batch was read against is gone by the post-write check; with
    ``newer`` the athlete has reconnected (a newer connection shares everything)."""
    from app.services import garmin_official

    def state(athlete_id, connection_id, permission):
        return bool(newer) if connection_id is garmin_official.ANY_CONNECTION else False

    stubs.after_write = state


def test_write_that_raced_a_purge_is_undone_scoped_to_what_it_wrote(stubs):
    _user(stubs, consented_at="2025-12-01T00:00:00+00:00")
    _gone_after_write(stubs)
    db = _db_with_jobs()
    stats = _run(ing.process_notification({"activities": [ACTIVITY], "dailies": [DAILY]}, db))
    assert stats == {"saved": 0, "skipped": 2, "failed": 0}
    calls = [c.kwargs for c in stubs.undo.call_args_list]
    assert calls == [
        {"activities": True, "health": False, "since": "2025-12-01T00:00:00+00:00",
         "workout_ids": ["w-1"], "dates": []},
        {"activities": False, "health": True, "since": "2025-12-01T00:00:00+00:00",
         "workout_ids": [], "dates": [DAILY["calendarDate"]]},
    ]
    assert stubs.post_checks[:2] == [("ath-1", "gen-1", "ACTIVITY_EXPORT"), ("ath-1", ing.garmin_official.ANY_CONNECTION, "ACTIVITY_EXPORT")]
    # Nothing counts as stored: no "last data" stamp, no debrief for the undone workout.
    stubs.mark_push.assert_not_called()
    assert stubs.spawned == [] and db.jobs.rows == []


def test_write_kept_when_a_newer_connection_covers_it(stubs):
    _user(stubs)
    _gone_after_write(stubs, newer=True)
    stats = _run(ing.process_notification({"hrv": [HRV]}, _db_with_jobs()))
    assert stats["saved"] == 1
    stubs.undo.assert_not_called()


def test_failed_post_write_read_is_not_undone(stubs):
    """Unknown is not gone: the purge's delayed second pass decides instead."""
    _user(stubs)
    stubs.after_write = None
    stats = _run(ing.process_notification({"hrv": [HRV]}, _db_with_jobs()))
    assert stats["saved"] == 1
    stubs.undo.assert_not_called()
    assert stubs.post_checks == [("ath-1", "gen-1", "HEALTH_EXPORT")]


def test_permission_withdrawn_during_a_health_write_undoes_those_days(stubs):
    _user(stubs)
    stubs.after_write = lambda a, c, p: p != "HEALTH_EXPORT"
    stats = _run(ing.process_notification({"sleeps": [{**DAILY, "calendarDate": "2025-12-29"}], "activities": [ACTIVITY]}, _db_with_jobs()))
    assert stats["saved"] == 1  # the activity stands
    [call] = stubs.undo.call_args_list
    assert call.kwargs["health"] is True and call.kwargs["dates"] == ["2025-12-29"]


def test_a_save_that_fails_part_way_is_still_checked(stubs, monkeypatch):
    _user(stubs)
    _gone_after_write(stubs)

    def bio(*a, **k):
        raise RuntimeError("db blip after the heart rate went in")

    monkeypatch.setattr(ing, "process_and_save_biometrics", bio)
    stats = _run(ing.process_notification({"dailies": [DAILY]}, _db_with_jobs()))
    assert stats["failed"] == 1
    assert stubs.undo.call_args.kwargs["dates"] == [DAILY["calendarDate"]]


def test_activity_file_written_after_the_connection_went_is_undone(stubs, mock_http, monkeypatch):
    _user(stubs)
    mock_http.routes[FILE_URL] = httpx.Response(200, content=FIT)
    monkeypatch.setattr(ing.garmin_svc, "_parse_fit", lambda data, aid: _parsed())
    _gone_after_write(stubs)
    db = _db_with_user()
    _stored(db, {"id": "w-9", "started_at": "2025-12-29T09:20:00+00:00", "duration_seconds": 3, "sport": "bike"})
    stats = _run(ing.process_notification({"activityFiles": [FILE_ENTRY]}, db))
    assert stats["skipped"] == 1
    stubs.streams.assert_called_once()  # it was written ...
    assert stubs.undo.call_args.kwargs["workout_ids"] == ["w-9"]  # ... and undone
    stubs.enqueue.assert_not_awaited()


# ---------------------------------------------------------------------------
# Delayed jobs: debrief and unknown kinds


def test_debrief_job_runs_the_claiming_debrief_and_is_deleted(monkeypatch):
    import app.services.coach_notifications as cn

    debrief = AsyncMock(return_value=None)
    monkeypatch.setattr(cn, "post_workout_debrief", debrief)
    db = _db_with_jobs()
    assert jobs.enqueue_debrief(db, "ath-1", "w-1") is True
    # A redelivered summary while it is queued doesn't queue a second one.
    assert jobs.enqueue_debrief(db, "ath-1", "w-1") is True
    [job] = db.jobs.rows
    assert job["kind"] == "debrief" and job["dedupe_key"] == "debrief:ath-1:w-1"
    claimed = {**job, "attempts": 1}
    db.rpc = lambda name, params: SimpleNamespace(execute=lambda: SimpleNamespace(data=[claimed]))
    assert _run(jobs.webhook_jobs_tick(db))["done"] == 1
    debrief.assert_awaited_once_with(db, "ath-1", "w-1")
    assert db.jobs.rows == []


def test_debrief_job_is_a_no_op_once_the_workout_was_debriefed(monkeypatch):
    """post_workout_debrief claims each workout once: the delayed job after the details
    already sent it (or a second run of the job) sends nothing."""
    import app.services.coach_notifications as cn

    monkeypatch.setattr(cn, "load_prefs", lambda db, a: {"types": {"debrief": {"on": True}}})
    claims = []
    monkeypatch.setattr(cn, "claim", lambda a, k, key: claims.append(key))
    db = _db_with_user()
    db.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value = (
        SimpleNamespace(data=[{"id": "w-1", "notified_at": "2025-12-29T10:00:00+00:00"}])
    )
    read = db.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute
    _run(jobs._run_debrief(db, {"athlete_id": "ath-1", "workout_id": "w-1"}))
    assert read.called and claims == []  # it looked, saw notified_at, sent nothing


def test_unknown_job_kind_is_left_queued_not_deleted():
    db = _db_with_jobs()
    db.jobs.rows.append({"id": "j-new", "kind": "from_a_newer_release", "payload": {}, "attempts": 1})
    assert _run(jobs._run_and_finish(db, dict(db.jobs.rows[0]))) == "unknown"
    assert [r["id"] for r in db.jobs.rows] == ["j-new"]


def test_delayed_job_is_due_later_not_now():
    db = _db_with_jobs()
    job = jobs.enqueue_webhook_job(db, jobs.KIND_DEBRIEF, {"athlete_id": "a", "workout_id": "w"}, delay_s=120)
    from datetime import datetime, timezone

    due = (datetime.fromisoformat(job["next_attempt_at"]) - datetime.now(timezone.utc)).total_seconds()
    assert 100 < due <= 120
