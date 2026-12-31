"""Delete Strava-sourced data (Strava API Agreement §6.3 and §7.4).

Used by the Strava webhook (athlete deauthorization, activity delete), by unlinking
Strava, and by ``backend/scripts/purge_strava_data.py`` for the one-time purge after
Strava was disabled.

What counts as Strava data on a canonical workout (see ``data_sources``):

* **Strava-only workout** (no other provider matched it): the whole row is deleted.
  ``activity_streams`` and ``activity_laps`` go with it (``ON DELETE CASCADE``); the
  gzip stream object in Storage is removed explicitly.
* **Merged workout** (Strava plus Garmin, WHOOP, Intervals.icu, HealthKit or manual):
  the row stays. Strava's own columns are cleared (``strava_activity_id``,
  ``raw_strava_payload``, ``strava_streams_fetched``, ``splits_*``, ``intervals*``, all
  written only by Strava ingest), Strava ids are dropped from ``source_ids``, and
  ``source``/``primary_source`` move to the best remaining provider. Laps Strava wrote
  are deleted (Strava's lap JSON has ``resource_state``; Garmin FIT laps don't). Streams
  are deleted unless Garmin or Intervals.icu created the workout: Strava ingest reuses an
  already-stored stream, so there the stream is theirs. Those are kept (counted as
  ``ambiguous_streams_kept``) unless ``purge_ambiguous_streams`` is set. When Strava
  outranked every other provider (only HealthKit / manual), the shared metrics are
  Strava's and are cleared too; timing and sport stay.

Every function here is synchronous (supabase-py calls); async callers use
``asyncio.to_thread``. All writes are no-ops under ``dry_run``.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

from app.services.data_sources import STRAVA, non_strava_sources
from app.services.stream_storage import BUCKET_ID, storage_object_path

logger = logging.getLogger(__name__)

# Columns needed to classify and rewrite a workout (raw_strava_payload is filtered on,
# never selected: it's the heavy column).
_COLUMNS = (
    "id, athlete_id, source, external_id, primary_source, source_ids, "
    "strava_activity_id, garmin_activity_id, strava_streams_fetched"
)
# Any Strava trace on a workout row.
_TOUCHED_FILTER = (
    "strava_activity_id.not.is.null,source.eq.strava,primary_source.eq.strava,"
    "strava_streams_fetched.is.true,raw_strava_payload.not.is.null,source_ids->strava.not.is.null"
)
# Columns only Strava ingest writes; cleared on a merged workout.
_STRAVA_ONLY_COLUMNS: dict[str, Any] = {
    "strava_activity_id": None,
    "raw_strava_payload": None,
    "strava_streams_fetched": False,
    "splits_metric": None,
    "splits_standard": None,
    "intervals": None,
    "intervals_source": None,
}
# Shared metrics Strava fills when it is the highest-ranked provider on a workout.
_STRAVA_WON_METRICS = (
    "title", "distance_m", "elevation_gain_m", "calories", "avg_power_w", "norm_power_w",
    "avg_pace_sec_km", "tss", "avg_hr", "max_hr", "hr_zone_0_pct", "hr_zone_1_pct",
    "hr_zone_2_pct", "hr_zone_3_pct", "hr_zone_4_pct", "hr_zone_5_pct", "strain_score",
)
# Providers whose ingest also writes activity_streams.
_OTHER_STREAM_SOURCES = frozenset({"garmin", "intervals_icu"})
_PAGE = 200


@dataclass
class PurgeReport:
    workouts_deleted: int = 0
    workouts_stripped: int = 0
    streams_deleted: int = 0
    ambiguous_streams_kept: int = 0
    laps_deleted: int = 0
    tokens_deleted: int = 0
    athletes: set[str] = field(default_factory=set)

    def add(self, other: "PurgeReport") -> None:
        self.workouts_deleted += other.workouts_deleted
        self.workouts_stripped += other.workouts_stripped
        self.streams_deleted += other.streams_deleted
        self.ambiguous_streams_kept += other.ambiguous_streams_kept
        self.laps_deleted += other.laps_deleted
        self.tokens_deleted += other.tokens_deleted
        self.athletes |= other.athletes

    def as_dict(self) -> dict[str, Any]:
        return {
            "workouts_deleted": self.workouts_deleted,
            "workouts_stripped": self.workouts_stripped,
            "streams_deleted": self.streams_deleted,
            "ambiguous_streams_kept": self.ambiguous_streams_kept,
            "laps_deleted": self.laps_deleted,
            "tokens_deleted": self.tokens_deleted,
            "athletes": len(self.athletes),
        }


def _data(resp: Any) -> list[dict[str, Any]]:
    data = getattr(resp, "data", None) if resp is not None else None
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        return [data]
    return []


def _strava_ids(source_ids: Any) -> list[str]:
    raw = source_ids.get(STRAVA) if isinstance(source_ids, dict) else None
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(x) for x in raw]
    return [str(raw)]


def _best_other_source(row: dict[str, Any]) -> str | None:
    from app.services.processing import SOURCE_PRIORITY

    others = non_strava_sources(row)
    if not others:
        return None
    return min(others, key=lambda s: SOURCE_PRIORITY.index(s) if s in SOURCE_PRIORITY else len(SOURCE_PRIORITY))


def _is_strava_lap(raw_lap: Any) -> bool:
    """Strava's lap objects carry ``resource_state`` and an ``activity`` ref; FIT laps don't."""
    return isinstance(raw_lap, dict) and (
        "resource_state" in raw_lap or isinstance(raw_lap.get("activity"), dict)
    )


def _delete_stream(db: Any, athlete_id: str, workout_id: str, *, dry_run: bool) -> int:
    """Remove the workout's stream row and its Storage object. Returns rows found."""
    rows = _data(
        db.table("activity_streams").select("id, storage_path").eq("workout_id", workout_id).execute()
    )
    if dry_run:
        return len(rows)
    paths = {r.get("storage_path") for r in rows if r.get("storage_path")}
    paths.add(storage_object_path(athlete_id, workout_id))
    try:
        db.storage.from_(BUCKET_ID).remove(sorted(paths))
    except Exception:  # noqa: BLE001 — the row delete below still goes ahead
        logger.warning("[strava.purge] storage remove failed workout_id=%s", workout_id, exc_info=True)
    if rows:
        db.table("activity_streams").delete().eq("workout_id", workout_id).execute()
    return len(rows)


def _delete_strava_laps(db: Any, workout_id: str, *, only_strava_shaped: bool, dry_run: bool) -> int:
    rows = _data(db.table("activity_laps").select("id, raw_lap").eq("workout_id", workout_id).execute())
    doomed = [r["id"] for r in rows if r.get("id") and (not only_strava_shaped or _is_strava_lap(r.get("raw_lap")))]
    if doomed and not dry_run:
        db.table("activity_laps").delete().in_("id", doomed).execute()
    return len(doomed)


def _delete_workout(db: Any, row: dict[str, Any], report: PurgeReport, *, dry_run: bool) -> None:
    athlete_id, workout_id = str(row["athlete_id"]), str(row["id"])
    # Streams/laps cascade with the row; the Storage object does not.
    report.streams_deleted += _delete_stream(db, athlete_id, workout_id, dry_run=dry_run)
    if not dry_run:
        db.table("workouts").delete().eq("id", workout_id).eq("athlete_id", athlete_id).execute()
    report.workouts_deleted += 1


def _strip_workout(
    db: Any,
    row: dict[str, Any],
    report: PurgeReport,
    *,
    activity_id: int | None,
    purge_ambiguous_streams: bool,
    dry_run: bool,
) -> None:
    """Remove Strava's contribution from a workout another provider also recorded.

    ``activity_id`` limits it to one Strava activity (a webhook delete); None removes all.
    """
    athlete_id, workout_id = str(row["athlete_id"]), str(row["id"])
    remaining_ids = [] if activity_id is None else [s for s in _strava_ids(row.get("source_ids")) if s != str(activity_id)]
    source_ids = dict(row.get("source_ids") or {})
    source_ids.pop(STRAVA, None)
    if remaining_ids:
        source_ids[STRAVA] = remaining_ids

    primary_detail = activity_id is None or str(row.get("strava_activity_id")) == str(activity_id)
    update: dict[str, Any] = {"source_ids": source_ids}
    best = _best_other_source(row)
    if primary_detail:
        update.update(_STRAVA_ONLY_COLUMNS)
        others = non_strava_sources(row)
        report.laps_deleted += _delete_strava_laps(
            db, workout_id, only_strava_shaped="garmin" in others, dry_run=dry_run
        )
        # Strava ingest reuses a stored stream rather than fetching its own (unless forced),
        # so on a workout Garmin / Intervals.icu created the stream is theirs. On any other
        # workout Strava wrote it.
        if row.get("source") in _OTHER_STREAM_SOURCES and not purge_ambiguous_streams:
            kept = _data(db.table("activity_streams").select("id").eq("workout_id", workout_id).execute())
            report.ambiguous_streams_kept += len(kept)
        else:
            report.streams_deleted += _delete_stream(db, athlete_id, workout_id, dry_run=dry_run)
        if row.get("primary_source") == STRAVA and best:
            # Strava outranked every other provider here (HealthKit / manual), so the shared
            # metrics are Strava's: drop them. Timing and sport stay so the entry still exists.
            update.update(dict.fromkeys(_STRAVA_WON_METRICS))
    if row.get("primary_source") == STRAVA and best and not remaining_ids:
        update["primary_source"] = best
    report.workouts_stripped += 1
    if dry_run:
        return
    db.table("workouts").update(update).eq("id", workout_id).eq("athlete_id", athlete_id).execute()

    # The row's own (source, external_id) is unique per athlete; re-home it to the best
    # remaining provider. Best effort: a clash leaves source='strava' on a row that has
    # no Strava data left (data_sources still sees the other provider in source_ids).
    if row.get("source") == STRAVA and best and not remaining_ids:
        ext = source_ids.get(best)
        if ext in (None, "", []) and best == "garmin":
            ext = row.get("garmin_activity_id")
        if isinstance(ext, (str, int)) and str(ext):
            try:
                db.table("workouts").update({"source": best, "external_id": str(ext)}).eq(
                    "id", workout_id
                ).eq("athlete_id", athlete_id).execute()
            except Exception:  # noqa: BLE001
                logger.warning("[strava.purge] could not re-home source workout_id=%s", workout_id, exc_info=True)


def _purge_rows(
    db: Any,
    rows: list[dict[str, Any]],
    report: PurgeReport,
    *,
    activity_id: int | None,
    purge_ambiguous_streams: bool,
    dry_run: bool,
) -> None:
    for row in rows:
        report.athletes.add(str(row["athlete_id"]))
        # Several Strava recordings (multi-device) can share one row: deleting one Strava
        # activity strips only its id while another is still there.
        others_strava = activity_id is not None and any(
            s != str(activity_id) for s in _strava_ids(row.get("source_ids"))
        )
        if not non_strava_sources(row) and not others_strava:
            _delete_workout(db, row, report, dry_run=dry_run)
        else:
            _strip_workout(
                db,
                row,
                report,
                activity_id=activity_id,
                purge_ambiguous_streams=purge_ambiguous_streams,
                dry_run=dry_run,
            )


def purge_strava_workouts(
    db: Any,
    *,
    athlete_id: str | None = None,
    dry_run: bool = False,
    purge_ambiguous_streams: bool = False,
) -> PurgeReport:
    """Purge Strava data from every workout (of one athlete, or all with ``None``)."""
    report = PurgeReport()
    last_id: str | None = None
    while True:
        q = db.table("workouts").select(_COLUMNS).or_(_TOUCHED_FILTER)
        if athlete_id is not None:
            q = q.eq("athlete_id", athlete_id)
        if last_id is not None:
            q = q.gt("id", last_id)
        rows = _data(q.order("id").limit(_PAGE).execute())
        if not rows:
            break
        _purge_rows(
            db, rows, report, activity_id=None, purge_ambiguous_streams=purge_ambiguous_streams, dry_run=dry_run
        )
        last_id = str(rows[-1]["id"])
        if len(rows) < _PAGE:
            break
    return report


def delete_strava_activity(db: Any, athlete_id: str, activity_id: int, *, dry_run: bool = False) -> PurgeReport:
    """A Strava activity was deleted (webhook ``aspect_type=delete``): drop what it gave us."""
    aid = int(activity_id)

    def base():
        return db.table("workouts").select(_COLUMNS).eq("athlete_id", athlete_id)

    queries = (
        base().eq("strava_activity_id", aid),
        # A duplicate recording merged into another workout (source_ids.strava list).
        base().filter("source_ids->strava", "cs", json.dumps([str(aid)])),
        # A Strava-only row whose strava_activity_id the old delete handler cleared is
        # still keyed by external_id.
        base().eq("source", STRAVA).eq("external_id", str(aid)),
    )
    rows: list[dict[str, Any]] = []
    seen: set[Any] = set()
    for q in queries:
        for r in _data(q.execute()):
            if r.get("id") not in seen:
                seen.add(r.get("id"))
                rows.append(r)
    report = PurgeReport()
    _purge_rows(db, rows, report, activity_id=aid, purge_ambiguous_streams=False, dry_run=dry_run)
    return report


def purge_strava_for_athlete(
    db: Any,
    athlete_id: str,
    *,
    dry_run: bool = False,
    purge_ambiguous_streams: bool = False,
) -> PurgeReport:
    """Everything Strava for one athlete: tokens, the athlete link and workout data."""
    # Workouts first: if that fails the token / strava_athlete_id link is still there, so
    # unlinking again or a repeated deauthorization event can find the athlete and retry.
    report = purge_strava_workouts(
        db, athlete_id=athlete_id, dry_run=dry_run, purge_ambiguous_streams=purge_ambiguous_streams
    )
    report.add(purge_strava_link(db, athlete_id, dry_run=dry_run))
    return report


def purge_strava_link(db: Any, athlete_id: str, *, dry_run: bool = False) -> PurgeReport:
    """Delete the athlete's Strava tokens and clear ``athletes.strava_athlete_id``."""
    report = PurgeReport(athletes={str(athlete_id)})
    tokens = _data(
        db.table("oauth_tokens").select("id").eq("athlete_id", athlete_id).eq("provider", STRAVA).execute()
    )
    report.tokens_deleted += len(tokens)
    if not dry_run:
        db.table("oauth_tokens").delete().eq("athlete_id", athlete_id).eq("provider", STRAVA).execute()
        db.table("athletes").update({"strava_athlete_id": None}).eq("id", athlete_id).execute()
    return report


def recompute_after_purge(db: Any, athlete_id: str) -> None:
    """Rebuild the PMC and day strain without the deleted workouts. Best effort."""
    from app.services.processing import recalculate_tss_history, refresh_all_daily_strain_sync

    try:
        recalculate_tss_history(athlete_id, db)
        refresh_all_daily_strain_sync(db, athlete_id)
    except Exception:  # noqa: BLE001
        logger.warning("[strava.purge] metric recompute failed athlete_id=%s", athlete_id, exc_info=True)
