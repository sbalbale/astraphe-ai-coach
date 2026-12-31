"""Workout provenance helpers: which rows came only from Strava.

Strava's API Agreement (in force 2026-06-01) bars sending Strava data to an AI model
(§5.3, §5.10) or exposing it over MCP (§5.16(b)). Strava is disabled
(``STRAVA_ENABLED=false``) and existing Strava data is purged
(``backend/scripts/purge_strava_data.py``), but every coach and MCP read also drops
Strava-only workouts, so a missed row or a re-enabled integration still never reaches
an LLM.

A canonical workout (see ``processing.find_or_create_canonical_workout``) records each
provider that matched it: the creating ``source``, ``source_ids`` (one key per provider;
Strava's is a list) and ``garmin_activity_id``. A workout is *Strava-only* when Strava
touched it and no other provider did. A merged workout is also Strava's when Strava is its
``primary_source`` (it outranked HealthKit / manual, so the shared metrics are Strava's).
Other merged workouts (Strava plus Garmin, WHOOP, Intervals.icu) stay visible: their
shared metrics come from that higher-ranked provider (``SOURCE_PRIORITY``).
"""
from __future__ import annotations

from typing import Any, Iterable

STRAVA = "strava"


def non_strava_sources(row: dict[str, Any]) -> set[str]:
    """Providers other than Strava that contributed to this workout row."""
    out: set[str] = set()
    source = row.get("source")
    if source and source != STRAVA:
        out.add(str(source))
    source_ids = row.get("source_ids")
    if isinstance(source_ids, dict):
        for key, value in source_ids.items():
            if key != STRAVA and value not in (None, "", []):
                out.add(str(key))
    if row.get("garmin_activity_id") is not None:
        out.add("garmin")
    return out


def touched_by_strava(row: dict[str, Any]) -> bool:
    """True when any Strava data or link is on the row."""
    source_ids = row.get("source_ids")
    return bool(
        row.get("source") == STRAVA
        or row.get("primary_source") == STRAVA
        or row.get("strava_activity_id") is not None
        or row.get("raw_strava_payload") is not None
        or row.get("strava_streams_fetched")
        or (isinstance(source_ids, dict) and source_ids.get(STRAVA))
    )


def is_strava_sourced(row: dict[str, Any]) -> bool:
    """True when the workout's data is Strava's: Strava is its only provider, or Strava
    outranked the others (``primary_source`` strava, e.g. merged with HealthKit or a
    manual entry), so its shared metrics came from Strava."""
    if not isinstance(row, dict):
        return False
    if row.get("primary_source") == STRAVA:
        return True
    return touched_by_strava(row) and not non_strava_sources(row)


def exclude_strava_sourced(rows: Iterable[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Drop Strava-only workouts from a list of workout rows."""
    return [r for r in (rows or []) if not is_strava_sourced(r)]


def _is_strava_item(item: Any) -> bool:
    return isinstance(item, dict) and item.get("source") == STRAVA


def scrub_strava_tool_result(result: Any) -> Any:
    """Last-line filter for a coach/MCP tool result (already-formatted dicts).

    Formatted workouts carry ``source`` = primary source; a Strava one is removed from
    any list and a top-level Strava workout becomes ``workout_not_found``.
    """
    if _is_strava_item(result):
        return {"error": "workout_not_found"}
    if isinstance(result, dict):
        return {k: scrub_strava_tool_result(v) for k, v in result.items()}
    if isinstance(result, list):
        return [scrub_strava_tool_result(v) for v in result if not _is_strava_item(v)]
    return result
