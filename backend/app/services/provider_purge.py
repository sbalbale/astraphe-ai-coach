"""Delete what one connected provider gave us when the athlete unlinks it.

* **WHOOP** — the WHOOP API terms (eff. 2026-10-06, §4.2(b)) require deleting WHOOP data
  when the member disconnects; no copies beyond what the service needs.
* **Intervals.icu** — its API terms (eff. 2026-12-31, cl. 5.4) don't require deletion on
  revocation by themselves, but data it passes through from other platforms (Garmin
  devices) keeps those platforms' restrictions (cl. 7.2), and our privacy policy says
  unlinking deletes that provider's data. So it's purged the same way.

(Strava has its own module, ``strava_purge``. The Garmin official connection runs its own
deregistration and calls ``purge_provider_workouts`` / ``strip_biometrics_row`` here with a
row filter, so only what came through Garmin's API is removed; see
``garmin_official.purge_garmin_data``.)

Modeled on ``strava_purge``. What counts as provider P's data:

* **Workouts.** A canonical workout records every provider that matched it (``source``,
  ``source_ids``, ``garmin_activity_id``, ``strava_activity_id``). A workout only P
  recorded is deleted (streams / laps cascade; the Storage object is removed explicitly).
  A merged workout stays: P's id leaves ``source_ids``; when P was ``primary_source`` it
  outranked the others, so the shared metrics are P's and are cleared (timing and sport
  stay; so do fields the athlete edited, ``user_edited_fields``) and the next best provider
  becomes primary; when P created the row, ``source`` / ``external_id`` move to the next
  best provider.
* **Streams and laps of a merged workout.** ``activity_streams.source`` /
  ``activity_laps.source`` record the provider whose ingest wrote them (the last writer
  owns them: a Garmin FIT file replacing a Strava stream makes it Garmin's). P's are
  deleted, other providers' kept, whoever else recorded the workout. A row with no
  provider recorded (NULL: written before the column existed, or by an older replica mid
  rollout) is treated as P's when P's ingest writes that kind of row (streams: Garmin,
  Strava, Intervals.icu; laps: Garmin, Strava, told apart by the lap's shape), and
  deleted: P's data can't be told from another provider's there, and unlinking promises
  P's data is gone (Garmin's terms require it). The cost is possibly deleting another
  provider's copy (``unattributed_streams_deleted`` / ``unattributed_laps_deleted``); a
  stream-less workout gets one again when that provider re-sends it (Strava's ingest and
  ``strava.hydrate_workout_streams`` fetch a missing stream; Garmin's official ingest
  writes one with the next activity details / file; Intervals.icu when the activity is
  synced again). A provider that writes no streams or laps (WHOOP, HealthKit) never
  removes an unattributed one.
* **Daily biometrics.** Each value's provider is in ``metric_sources`` (older rows: the
  row's ``hrv_source``, which is what the merge falls back to). P's values are cleared,
  with the scores computed from them (sleep score from P's sleep; recovery and
  readiness from P's HRV / resting HR). A row left with no measured value is deleted.
* **Per-source tables:** ``sleep_periods``, ``sleep_stage_segments``,
  ``heart_rate_series`` and ``weigh_ins`` rows with ``source`` = P are deleted.

Every function is synchronous (supabase-py); async callers use ``asyncio.to_thread``.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from app.services.stream_storage import BUCKET_ID, storage_object_path

logger = logging.getLogger(__name__)

WHOOP = "whoop"
INTERVALS_ICU = "intervals_icu"
HEALTHKIT = "healthkit"
PURGEABLE_PROVIDERS = frozenset({WHOOP, INTERVALS_ICU, HEALTHKIT})

# Providers whose ingest writes activity_streams / activity_laps (also history import,
# "file_import", which is never purged). Used only for rows with no provider recorded.
_STREAM_WRITERS = frozenset({"garmin", "intervals_icu", "strava"})
_LAP_WRITERS = frozenset({"garmin", "strava"})
_WORKOUT_COLUMNS = (
    "id, athlete_id, source, external_id, primary_source, source_ids, "
    "strava_activity_id, garmin_activity_id, user_edited_fields"
)
# Shared metrics the primary (highest-ranked) provider fills; same set strava_purge clears.
_PRIMARY_METRICS = (
    "title", "distance_m", "elevation_gain_m", "calories", "avg_power_w", "norm_power_w",
    "avg_pace_sec_km", "tss", "avg_hr", "max_hr", "hr_zone_0_pct", "hr_zone_1_pct",
    "hr_zone_2_pct", "hr_zone_3_pct", "hr_zone_4_pct", "hr_zone_5_pct", "strain_score",
)
# Measured biometric fields with a per-value provider (processing._BIOMETRIC_FIELD_SOURCES).
_BIO_FIELDS = (
    "hrv_rmssd", "resting_hr", "skin_temp", "spo2_pct", "skin_temp_deviation_c", "weight_kg",
    "height_cm", "sleep_duration_min", "sleep_in_bed_min", "sleep_deep_pct", "sleep_rem_pct",
    "sleep_light_pct", "sleep_awake_pct", "sleep_bedtime", "sleep_wakeup",
)
_SLEEP_FIELDS = frozenset(f for f in _BIO_FIELDS if f.startswith("sleep_"))
_RECOVERY_INPUTS = frozenset({"hrv_rmssd", "resting_hr"})
_PER_SOURCE_TABLES = ("sleep_periods", "sleep_stage_segments", "heart_rate_series", "weigh_ins")
_PAGE = 500


@dataclass
class ProviderPurgeReport:
    provider: str
    workouts_deleted: int = 0
    workouts_stripped: int = 0
    streams_deleted: int = 0
    unattributed_streams_deleted: int = 0
    laps_deleted: int = 0
    unattributed_laps_deleted: int = 0
    biometrics_deleted: int = 0
    biometrics_stripped: int = 0
    rows_deleted: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "workouts_deleted": self.workouts_deleted,
            "workouts_stripped": self.workouts_stripped,
            "streams_deleted": self.streams_deleted,
            "unattributed_streams_deleted": self.unattributed_streams_deleted,
            "laps_deleted": self.laps_deleted,
            "unattributed_laps_deleted": self.unattributed_laps_deleted,
            "biometrics_deleted": self.biometrics_deleted,
            "biometrics_stripped": self.biometrics_stripped,
            **{f"{t}_deleted": n for t, n in self.rows_deleted.items()},
        }


def _data(resp: Any) -> list[dict[str, Any]]:
    data = getattr(resp, "data", None) if resp is not None else None
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        return [data]
    return []


def _has(value: Any) -> bool:
    return value not in (None, "", [], {})


def workout_providers(row: dict[str, Any]) -> set[str]:
    """Every provider that contributed to a canonical workout row."""
    out: set[str] = set()
    if row.get("source"):
        out.add(str(row["source"]))
    source_ids = row.get("source_ids")
    if isinstance(source_ids, dict):
        out.update(str(k) for k, v in source_ids.items() if _has(v))
    if row.get("garmin_activity_id") is not None:
        out.add("garmin")
    if row.get("strava_activity_id") is not None:
        out.add("strava")
    return out


def _best(providers: set[str]) -> str | None:
    from app.services.processing import SOURCE_PRIORITY

    if not providers:
        return None
    return min(providers, key=lambda s: SOURCE_PRIORITY.index(s) if s in SOURCE_PRIORITY else len(SOURCE_PRIORITY))


def _is_strava_lap(raw_lap: Any) -> bool:
    """Strava's lap objects carry ``resource_state`` and an ``activity`` ref; FIT laps don't."""
    return isinstance(raw_lap, dict) and (
        "resource_state" in raw_lap or isinstance(raw_lap.get("activity"), dict)
    )


def _stream_is_providers(stream: dict[str, Any], provider: str) -> bool:
    """Did ``provider`` write this stream row? NULL provenance: yes when it writes streams."""
    src = stream.get("source")
    return src == provider if src else provider in _STREAM_WRITERS


def _lap_is_providers(lap: dict[str, Any], provider: str) -> bool:
    """Did ``provider`` write this lap? NULL provenance: yes when it writes laps and the
    lap has its shape (Strava's lap objects vs FIT / Garmin laps)."""
    src = lap.get("source")
    if src:
        return src == provider
    return provider in _LAP_WRITERS and _is_strava_lap(lap.get("raw_lap")) == (provider == "strava")


def _delete_stream(db: Any, athlete_id: str, workout_id: str) -> int:
    rows = _data(db.table("activity_streams").select("id, storage_path").eq("workout_id", workout_id).execute())
    paths = {r.get("storage_path") for r in rows if r.get("storage_path")}
    paths.add(storage_object_path(athlete_id, workout_id))
    try:
        db.storage.from_(BUCKET_ID).remove(sorted(paths))
    except Exception:  # noqa: BLE001 — the row delete still goes ahead
        logger.warning("[provider.purge] storage remove failed workout_id=%s", workout_id, exc_info=True)
    if rows:
        db.table("activity_streams").delete().eq("workout_id", workout_id).execute()
    return len(rows)


def _purge_streams_and_laps(
    db: Any, athlete_id: str, workout_id: str, provider: str, report: ProviderPurgeReport
) -> None:
    """On a workout other providers keep: delete the stream / laps ``provider`` wrote."""
    streams = _data(
        db.table("activity_streams").select("id, storage_path, source").eq("workout_id", workout_id).execute()
    )
    # One stream row per workout (unique workout_id).
    if streams and _stream_is_providers(streams[0], provider):
        stream = streams[0]
        # Compare-and-act: another provider's ingest re-writing the row meanwhile (same
        # row, same Storage path, new source) keeps it. The blob goes only with the row.
        q = db.table("activity_streams").delete().eq("id", stream["id"])
        q = q.eq("source", stream["source"]) if stream.get("source") else q.is_("source", "null")
        if _data(q.execute()):
            paths = {stream.get("storage_path"), storage_object_path(athlete_id, workout_id)} - {None, ""}
            try:
                db.storage.from_(BUCKET_ID).remove(sorted(paths))
            except Exception:  # noqa: BLE001 — the row is gone; an orphaned blob is unreadable
                logger.warning("[provider.purge] storage remove failed workout_id=%s", workout_id, exc_info=True)
            report.streams_deleted += 1
            if not stream.get("source"):
                report.unattributed_streams_deleted += 1
    laps = _data(db.table("activity_laps").select("id, raw_lap, source").eq("workout_id", workout_id).execute())
    doomed = [lap for lap in laps if lap.get("id") and _lap_is_providers(lap, provider)]
    if doomed:
        db.table("activity_laps").delete().in_("id", [lap["id"] for lap in doomed]).execute()
        report.laps_deleted += len(doomed)
        report.unattributed_laps_deleted += sum(1 for lap in doomed if not lap.get("source"))


def _purge_workout(db: Any, row: dict[str, Any], provider: str, report: ProviderPurgeReport) -> None:
    athlete_id, workout_id = str(row["athlete_id"]), str(row["id"])
    others = workout_providers(row) - {provider}
    if not others:
        # Only this provider recorded it. Streams / laps cascade with the row; the
        # Storage object does not.
        report.streams_deleted += _delete_stream(db, athlete_id, workout_id)
        db.table("workouts").delete().eq("id", workout_id).eq("athlete_id", athlete_id).execute()
        report.workouts_deleted += 1
        return

    source_ids = dict(row.get("source_ids") or {})
    source_ids.pop(provider, None)
    update: dict[str, Any] = {"source_ids": source_ids}
    if provider == "garmin":
        # Garmin's own id and "Garmin [device]" label go with its data.
        update.update({"garmin_activity_id": None, "device_name": None, "via_garmin_api": False})
    best = _best(others)
    if row.get("primary_source") == provider:
        # It outranked every other provider here, so the shared metrics are its own, except
        # what the athlete edited (their value, which a provider re-sync doesn't overwrite
        # either: processing._drop_user_edited_fields).
        edited = set(row.get("user_edited_fields") or [])
        update.update(dict.fromkeys(m for m in _PRIMARY_METRICS if m not in edited))
        update["primary_source"] = best
    _purge_streams_and_laps(db, athlete_id, workout_id, provider, report)
    db.table("workouts").update(update).eq("id", workout_id).eq("athlete_id", athlete_id).execute()
    report.workouts_stripped += 1

    # (source, external_id) is unique per athlete: re-home the row to the best remaining
    # provider. Best effort; on a clash the row keeps source=P with no P data left on it.
    if row.get("source") == provider and best:
        ext = source_ids.get(best)
        if not isinstance(ext, (str, int)) or str(ext) == "":
            ext = row.get("garmin_activity_id") if best == "garmin" else (
                row.get("strava_activity_id") if best == "strava" else None
            )
        if isinstance(ext, list):
            ext = ext[0] if ext else None
        try:
            db.table("workouts").update(
                {"source": best, "external_id": str(ext) if ext not in (None, "") else None}
            ).eq("id", workout_id).eq("athlete_id", athlete_id).execute()
        except Exception:  # noqa: BLE001
            logger.warning("[provider.purge] could not re-home source workout_id=%s", workout_id, exc_info=True)


def purge_provider_workouts(
    db: Any,
    athlete_id: str,
    provider: str,
    report: ProviderPurgeReport,
    *,
    row_filter: Callable[[dict[str, Any]], bool] | None = None,
    extra_columns: str | None = None,
    workout_ids: Any = None,
) -> None:
    """Purge ``provider`` from every workout it touched; ``row_filter`` (given the row with
    ``extra_columns`` selected too) limits it to some of them. ``workout_ids`` (an
    iterable of ids): only those workouts are read (empty: nothing to do)."""
    ids = None if workout_ids is None else sorted({str(w) for w in workout_ids})
    if ids is not None and not ids:
        return
    touched = f"source.eq.{provider},primary_source.eq.{provider},source_ids->{provider}.not.is.null"
    if provider == "garmin":
        touched += ",garmin_activity_id.not.is.null"
    cols = _WORKOUT_COLUMNS + (f", {extra_columns}" if extra_columns else "")
    last_id: str | None = None
    while True:
        q = db.table("workouts").select(cols).eq("athlete_id", athlete_id).or_(touched)
        if ids is not None:
            q = q.in_("id", ids)
        if last_id is not None:
            q = q.gt("id", last_id)
        rows = _data(q.order("id").limit(_PAGE).execute())
        for row in rows:
            if row_filter is not None and not row_filter(row):
                continue
            _purge_workout(db, row, provider, report)
        if len(rows) < _PAGE:
            return
        last_id = str(rows[-1]["id"])


def _value_source(row: dict[str, Any], metric_sources: dict[str, Any], fld: str) -> str | None:
    # Same fallback as processing._choose_biometric_metric.
    src = metric_sources.get(fld) or row.get("hrv_source")
    return str(src) if src else None


def strip_biometrics_row(row: dict[str, Any], provider: str) -> dict[str, Any] | None:
    """The update that removes ``provider``'s values from one biometrics row, ``{}`` when
    it has none, or ``None`` when nothing measured would be left (delete the row)."""
    metric_sources = dict(row.get("metric_sources") or {})
    doomed = [f for f in _BIO_FIELDS if _has(row.get(f)) and _value_source(row, metric_sources, f) == provider]
    doomed_sources = [f for f, s in metric_sources.items() if s == provider and f not in doomed]
    if not doomed and not doomed_sources and row.get("hrv_source") != provider:
        return {}
    remaining = [f for f in _BIO_FIELDS if _has(row.get(f)) and f not in doomed]
    if not remaining:
        return None
    update: dict[str, Any] = dict.fromkeys(doomed)
    for f in doomed + doomed_sources:
        metric_sources.pop(f, None)
    # Legacy rows: hrv_source labelled every value; keep the label honest for what's left.
    for f in remaining:
        if f not in metric_sources and row.get("hrv_source") and row.get("hrv_source") != provider:
            metric_sources[f] = row["hrv_source"]
    if _SLEEP_FIELDS & set(doomed):
        update["sleep_score"] = None
        metric_sources.pop("sleep_score", None)
    if _RECOVERY_INPUTS & set(doomed):
        update["recovery_score"] = None
        update["readiness_score"] = None
        metric_sources.pop("recovery_score", None)
        metric_sources.pop("readiness_score", None)
    if row.get("hrv_source") == provider or "hrv_rmssd" in doomed:
        nxt = metric_sources.get("hrv_rmssd") if _has(row.get("hrv_rmssd")) and "hrv_rmssd" not in doomed else None
        update["hrv_source"] = nxt
    update["metric_sources"] = metric_sources
    return update


def purge_provider_biometrics(db: Any, athlete_id: str, provider: str, report: ProviderPurgeReport) -> None:
    cols = "id, date, hrv_source, metric_sources, " + ", ".join(_BIO_FIELDS)
    start = 0
    while True:
        rows = _data(
            db.table("biometrics").select(cols).eq("athlete_id", athlete_id).order("date")
            .range(start, start + _PAGE - 1).execute()
        )
        deleted_here = 0
        for row in rows:
            update = strip_biometrics_row(row, provider)
            if update == {}:
                continue
            if update is None:
                db.table("biometrics").delete().eq("id", row["id"]).eq("athlete_id", athlete_id).execute()
                report.biometrics_deleted += 1
                deleted_here += 1
            else:
                db.table("biometrics").update(update).eq("id", row["id"]).eq("athlete_id", athlete_id).execute()
                report.biometrics_stripped += 1
        if len(rows) < _PAGE:
            return
        # Deleted rows shift the window back.
        start += _PAGE - deleted_here


def purge_provider_for_athlete(db: Any, athlete_id: str, provider: str) -> ProviderPurgeReport:
    """Delete everything ``provider`` contributed to this athlete's data. Idempotent.
    Raises on a database error (the caller keeps the link so unlinking can be retried)."""
    if provider not in PURGEABLE_PROVIDERS:
        raise ValueError(f"no purge for provider {provider!r}")
    report = ProviderPurgeReport(provider=provider)
    purge_provider_workouts(db, athlete_id, provider, report)
    purge_provider_biometrics(db, athlete_id, provider, report)
    for table in _PER_SOURCE_TABLES:
        found = _data(
            db.table(table).delete().eq("athlete_id", athlete_id).eq("source", provider).execute()
        )
        report.rows_deleted[table] = len(found)
    return report


def recompute_after_provider_purge(db: Any, athlete_id: str) -> None:
    """Rebuild the PMC and day strain without the deleted workouts. Best effort."""
    from app.services.processing import recalculate_tss_history, refresh_all_daily_strain_sync

    try:
        recalculate_tss_history(athlete_id, db)
        refresh_all_daily_strain_sync(db, athlete_id)
    except Exception:  # noqa: BLE001
        logger.warning("[provider.purge] metric recompute failed athlete_id=%s", athlete_id, exc_info=True)
