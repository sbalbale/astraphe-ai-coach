"""A Garmin poll that only re-sees stored activities must not recompute TSS / rebuild the PMC,
and the recompute itself reads only what it needs (fewer round trips and rows)."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from app.models.workout import WorkoutPayload
from app.services import garmin as garmin_service
from app.services import processing


def _run(coro):
    return asyncio.run(coro)


class _Query:
    """Chainable stand-in for a supabase-py query: every builder returns itself."""

    def __init__(self, db: "_RecordingDB", table: str):
        self._db = db
        self._table = table
        self.select_cols: str | None = None
        self.or_filter: str | None = None

    def select(self, cols="*", *a, **k):
        self.select_cols = cols
        return self

    def or_(self, f, *a, **k):
        self.or_filter = f
        return self

    def __getattr__(self, name):  # eq / order / range / single / update / ...
        return lambda *a, **k: self

    def execute(self):
        data = self._db.data_for(self)
        self._db.rows_fetched += len(data) if isinstance(data, list) else (1 if data else 0)
        return SimpleNamespace(data=data)


class _RecordingDB:
    def __init__(self, workouts: list[dict], athlete: dict | None = None):
        self.workouts = workouts
        self.athlete = athlete or {"max_hr": 190, "resting_hr": 50}
        self.tables: list[str] = []
        self.queries: list[_Query] = []
        self.rows_fetched = 0
        self._served = False

    def table(self, name):
        self.tables.append(name)
        q = _Query(self, name)
        self.queries.append(q)
        return q

    def data_for(self, q: _Query):
        if q._table == "workouts" and q.select_cols and q.select_cols != "tss,rpe":
            if self._served:  # one page
                return []
            self._served = True
            return list(self.workouts)
        if q._table == "athletes":
            return dict(self.athlete)
        return []


def _zero_row(i: int, **extra) -> dict:
    row = {
        "id": f"w{i}",
        "source": "garmin",
        "sport": "strength",
        "started_at": f"2026-05-{(i % 27) + 1:02d}T10:00:00+00:00",
        "duration_seconds": 1800,
        "tss": 0.0,
    }
    row.update(extra)
    return row


# --------------------------------------------------------------------------
# sync_activities_for_athlete: re-seen activities don't recompute
# --------------------------------------------------------------------------


def _sync_with(changed, *, force=False, error=None, deleted=0, activities=None):
    """Poll two activities; ``changed`` is what each save reports in its outcome."""

    async def fake_save(client, activity, athlete_id, db, **kw):
        if kw.get("outcome") is not None and changed is not None:
            kw["outcome"]["changed"] = changed
        if error is not None:
            raise error
        return True, False

    async def fake_split(client, db, athlete_id, parent_id, stats=None):
        if stats is not None:
            stats["deleted"] = stats.get("deleted", 0) + deleted
        return []

    client = MagicMock()
    client.get_activities_by_date.return_value = activities or [{"activityId": 1}, {"activityId": 2}]
    with patch.object(garmin_service, "get_client_for_athlete", return_value=client), patch.object(
        garmin_service, "persist_session"
    ), patch.object(
        garmin_service, "_save_one_activity", side_effect=fake_save
    ), patch.object(garmin_service, "split_multisport", side_effect=fake_split), patch.object(
        garmin_service, "recompute_workout_tss_for_athlete", AsyncMock()
    ) as recompute, patch.object(
        garmin_service, "recalculate_tss_history"
    ) as recalc, patch.object(
        garmin_service, "invalidate_context_cache"
    ) as invalidate, patch.object(garmin_service.asyncio, "sleep", AsyncMock()):
        try:
            result = _run(
                garmin_service.sync_activities_for_athlete(
                    "a1", MagicMock(), date(2026, 5, 1), date(2026, 5, 2), force_recompute=force
                )
            )
        except garmin_service.GarminRateLimitedError:
            result = None
    return result, recompute, recalc, invalidate


def test_poll_reseeing_only_stored_activities_triggers_no_recompute():
    result, recompute, recalc, invalidate = _sync_with(False)
    # Still reported as synced workouts (the count callers / logs show is unchanged).
    assert result == {"workouts": 2, "streams": 0, "connected": 1}
    recompute.assert_not_awaited()
    recalc.assert_not_called()
    invalidate.assert_not_called()


def test_poll_with_a_new_activity_recomputes_once():
    result, recompute, recalc, _ = _sync_with(True)
    assert result["workouts"] == 2
    recompute.assert_awaited_once()
    recalc.assert_called_once()


def test_save_stub_without_outcome_still_recomputes():
    _, recompute, recalc, _ = _sync_with(None)
    recompute.assert_awaited_once()
    recalc.assert_called_once()


def test_force_recompute_rebuilds_with_nothing_new():
    _, recompute, recalc, _ = _sync_with(False, force=True)
    recompute.assert_awaited_once()
    recalc.assert_called_once()


def test_rate_limit_after_a_new_row_still_recomputes():
    _, recompute, recalc, _ = _sync_with(True, error=garmin_service.GarminRateLimitedError("429"))
    recompute.assert_awaited_once()
    recalc.assert_called_once()


def test_error_after_a_new_row_still_recomputes():
    _, recompute, _, _ = _sync_with(True, error=RuntimeError("fit parse"))
    recompute.assert_awaited_once()


def test_deleted_multisport_parent_recomputes():
    parent = {"activityId": 77, "activityType": {"typeKey": "multi_sport"}, "parent": True}
    with patch.object(garmin_service, "is_multisport_parent", side_effect=lambda a: a.get("parent", False)):
        _, recompute, recalc, _ = _sync_with(False, deleted=1, activities=[parent])
    recompute.assert_awaited_once()
    recalc.assert_called_once()


def test_poll_forces_recompute_on_the_first_poll_of_a_day():
    db = MagicMock()
    for cursor, expected in ((date(2026, 5, 1), True), (date(2026, 5, 2), False), (None, True)):
        with patch.object(garmin_service, "_claim_sync_lock", return_value=True), patch.object(
            garmin_service, "_release_sync_lock"
        ), patch.object(garmin_service, "_sync_end_date", return_value=date(2026, 5, 2)), patch.object(
            garmin_service, "_read_poll_cursor", return_value=cursor
        ), patch.object(garmin_service, "_write_poll_cursor"), patch.object(
            garmin_service, "sync_activities_for_athlete", AsyncMock(return_value={"connected": 1})
        ) as sync, patch.object(garmin_service, "sync_biometrics_for_athlete", AsyncMock()):
            _run(garmin_service._poll_one_athlete("a1", db))
        assert sync.await_args.kwargs["force_recompute"] is expected, cursor


def _save_one(outcome: dict, *, streams_stored: bool, streams_saved: bool = False):
    async def fake_save(payload, athlete_id, db, **kwargs):
        kwargs["outcome"].update(outcome)
        return "w1"

    payload = SimpleNamespace(duration_seconds=1800, workout_type="run", start_time=datetime(2026, 5, 1, tzinfo=timezone.utc))
    with patch.object(garmin_service, "build_workout_payload", return_value=payload), patch.object(
        garmin_service, "process_and_save_workout", side_effect=fake_save
    ), patch.object(garmin_service, "_streams_already_stored", return_value=streams_stored), patch.object(
        garmin_service, "download_and_parse_fit", return_value=({}, [])
    ), patch.object(
        garmin_service, "_upsert_activity_streams", return_value=streams_saved
    ), patch.object(garmin_service, "_update_workout_hr_zones_from_streams"), patch(
        "app.services.coach_notifications.post_workout_debrief", AsyncMock()
    ):
        out: dict = {}
        result = _run(
            garmin_service._save_one_activity(MagicMock(), {"activityId": 9}, "a1", MagicMock(), outcome=out)
        )
    return result, out.get("changed")


def test_save_one_activity_reseen_unchanged_is_not_changed():
    assert _save_one({"created": False, "changed": False}, streams_stored=True) == ((True, False), False)


def test_save_one_activity_new_row_is_changed():
    assert _save_one({"created": True, "changed": True}, streams_stored=True) == ((True, False), True)


def test_save_one_activity_changed_row_is_changed():
    assert _save_one({"created": False, "changed": True}, streams_stored=True) == ((True, False), True)


def test_save_one_activity_streams_stored_now_is_changed():
    assert _save_one({"created": False, "changed": False}, streams_stored=False, streams_saved=True) == ((True, True), True)


# --------------------------------------------------------------------------
# process_and_save_workout: outcome + passed-in athlete / anchors
# --------------------------------------------------------------------------


def _save(row, created, payload, **kwargs):
    with patch.object(
        processing, "find_or_create_canonical_workout", AsyncMock(return_value=(row, created))
    ), patch.object(processing, "_workouts_update_by_id_sync") as upd, patch.object(
        processing, "_fetch_athlete_for_workout_sync", return_value={}
    ) as fetch_athlete, patch(
        "app.services.anchor_history.load_history", return_value=[]
    ) as load_history:
        outcome: dict = {}
        _run(
            processing.process_and_save_workout(
                payload, "a1", MagicMock(), skip_tss_recalc=True, skip_daily_strain_refresh=True,
                outcome=outcome, **kwargs,
            )
        )
    return outcome, upd, fetch_athlete, load_history


def _payload(**kw):
    base = dict(source="garmin", sport="strength", started_at="2026-05-20T10:00:00Z", duration_seconds=1800)
    base.update(kw)
    return WorkoutPayload(**base)


def test_outcome_created():
    outcome, *_ = _save({"id": "w1"}, True, _payload())
    assert outcome == {"created": True, "changed": True}


def test_outcome_reseen_unchanged_workout():
    payload = _payload()
    first, upd, *_ = _save({"id": "w1"}, True, payload)
    written = upd.call_args[0][2]
    stored = {"id": "w1", **{k: v for k, v in written.items() if v is not None}}
    stored["started_at"] = "2026-05-20T10:00:00Z"  # as the database echoes it back
    outcome, *_ = _save(stored, False, payload)
    assert outcome == {"created": False, "changed": False}


def test_outcome_changed_duration():
    payload = _payload()
    _, upd, *_ = _save({"id": "w1"}, True, payload)
    stored = {"id": "w1", **{k: v for k, v in upd.call_args[0][2].items() if v is not None}}
    outcome, *_ = _save(stored, False, _payload(duration_seconds=2400))
    assert outcome["changed"] is True


def test_passed_athlete_and_history_skip_their_reads():
    _, _, fetch_athlete, load_history = _save({"id": "w1"}, True, _payload(), athlete={}, anchor_history=[])
    fetch_athlete.assert_not_called()
    load_history.assert_not_called()


def test_default_reads_athlete_and_history():
    _, _, fetch_athlete, load_history = _save({"id": "w1"}, True, _payload())
    fetch_athlete.assert_called_once()
    load_history.assert_called_once()


def test_changes_metrics_tolerates_numeric_rounding_and_ts_formats():
    row = {"tss": 42.12, "strain_score": 7, "started_at": "2026-05-20T10:00:00+00:00", "duration_seconds": 60, "sport": "run"}
    same = {"tss": 42.1234, "strain_score": 7.0, "started_at": "2026-05-20T10:00:00Z", "duration_seconds": 60, "sport": "run", "title": "x"}
    assert processing._workout_update_changes_metrics(row, same) is False
    assert processing._workout_update_changes_metrics(row, {**same, "tss": 43.0}) is True
    assert processing._workout_update_changes_metrics(row, {**same, "started_at": "2026-05-20T11:00:00Z"}) is True
    assert processing._workout_update_changes_metrics({**row, "tss": None}, same) is True
    # Keys left None aren't written, so they can't change anything.
    assert processing._workout_update_changes_metrics(row, {"tss": None, "strain_score": None}) is False


# --------------------------------------------------------------------------
# recompute_workout_tss_for_athlete: fewer reads
# --------------------------------------------------------------------------


def test_recompute_filters_in_sql_and_selects_only_needed_columns():
    db = _RecordingDB([])
    with patch.object(processing, "process_and_save_workout", AsyncMock()) as save:
        assert _run(processing.recompute_workout_tss_for_athlete("a1", db)) == 0
    save.assert_not_awaited()
    q = db.queries[0]
    assert q.select_cols != "*" and "raw_strava_payload" not in q.select_cols
    assert q.or_filter == processing._RECOMPUTE_TSS_FILTER
    assert "tss.is.null" in q.or_filter
    # Nothing to score: no athlete / anchor history read.
    assert db.tables == ["workouts"]


def test_recompute_reads_athlete_and_anchor_history_once():
    rows = [_zero_row(i, hr_zone_2_pct=100) for i in range(5)]
    db = _RecordingDB(rows)
    with patch.object(processing, "process_and_save_workout", AsyncMock()) as save:
        assert _run(processing.recompute_workout_tss_for_athlete("a1", db)) == 5
    assert db.tables.count("athletes") == 1
    assert db.tables.count("athlete_anchor_history") == 1
    for call in save.await_args_list:
        assert call.kwargs["athlete"] == db.athlete
        assert call.kwargs["anchor_history"] == []
        assert call.kwargs["recompute"] is True


def test_recompute_skips_rows_already_scored():
    # The SQL filter excludes them; a stale/mocked response still mustn't reprocess them.
    db = _RecordingDB([_zero_row(1, tss=55.0), _zero_row(2, hr_zone_1_pct=100)])
    with patch.object(processing, "process_and_save_workout", AsyncMock()) as save:
        assert _run(processing.recompute_workout_tss_for_athlete("a1", db)) == 1
    assert save.await_count == 1


def test_recompute_round_trips_per_workout_drop():
    """End to end through process_and_save_workout (find-or-create stubbed): the athlete row
    and anchor history are no longer read once per workout."""
    rows = [_zero_row(i, hr_zone_2_pct=100) for i in range(10)]
    db = _RecordingDB(rows)

    async def fake_find(db_, athlete_id, *a, **k):
        return {"id": "w"}, False

    with patch.object(processing, "find_or_create_canonical_workout", side_effect=fake_find), patch.object(
        processing, "spawn_background", side_effect=lambda coro: coro.close()
    ):
        _run(processing.recompute_workout_tss_for_athlete("a1", db))
    assert db.tables.count("athletes") == 1
    assert db.tables.count("athlete_anchor_history") == 1
