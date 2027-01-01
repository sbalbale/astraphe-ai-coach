"""Per-connection data-source controls for MCP tool calls.

What a connected AI app may read is set per connection (OAuth client) by the user in the
app (Profile > Connected AI apps), stored in `public.mcp_connection_settings`:

- Strava: never (Strava API Agreement §5.16(b) bans exposing Strava data over MCP).
- WHOOP: only if the user opted in for this app (WHOOP API terms: explicit opt-in before
  third parties see WHOOP data).
- Garmin: only if Garmin has approved MCP sharing (`GARMIN_MCP_APPROVED`, default false)
  and the user opted in for this app.
- Coach memory: only if the user opted in for this app. Coach chats are never exposed.

The database enforces the same rules for these tokens with restrictive RLS policies
(supabase/migrations/20261231223605_mcp_data_source_controls.sql), so a client calling
PostgREST directly with its token gets no more than the tools return. This module is the
application-level half: it filters tool results and refuses tool calls that would touch
blocked data, and it fails closed (everything optional off) if the settings can't be read.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable

from astraphe_mcp.config import settings

logger = logging.getLogger(__name__)

STRAVA = "strava"
WHOOP = "whoop"
GARMIN = "garmin"

MEMORIES_NOT_SHARED = {
    "error": "memories_not_shared",
    "message": (
        "Coach memory isn't shared with this app. The athlete can turn it on in Astraphe AI: "
        "Profile > Connected AI apps."
    ),
}
WORKOUT_NOT_FOUND = {"error": "workout_not_found"}

# Tools whose args name workouts, and the arg keys that do.
_WORKOUT_ID_ARGS: dict[str, tuple[str, ...]] = {
    "get_workout_summary": ("workout_id",),
    "get_workout_streams_window": ("workout_id",),
    "compare_workouts": ("workout_id_a", "workout_id_b", "workout_id"),
}

# get_biometrics_for_dates fields -> keys that may hold their provenance in
# biometrics.metric_sources (processing.py writes skin temperature as "skin_temp").
_BIOMETRIC_FIELD_SOURCES: dict[str, tuple[str, ...]] = {
    "hrv_rmssd": ("hrv_rmssd",),
    "resting_hr": ("resting_hr",),
    "spo2_pct": ("spo2_pct",),
    "skin_temp_deviation_c": ("skin_temp_deviation_c", "skin_temp"),
    "sleep_duration_min": ("sleep_duration_min",),
    "sleep_score": ("sleep_score",),
    "recovery_score": ("recovery_score",),
    "readiness_score": ("readiness_score",),
    "strain_score": ("strain_score",),
}

_WORKOUT_PROVENANCE_COLUMNS = "id,source,primary_source,source_ids,garmin_activity_id,strava_activity_id"


@dataclass(frozen=True)
class ConnectionPolicy:
    """What one connection may read. The defaults are the fail-closed state."""

    share_whoop: bool = False
    share_garmin: bool = False
    share_memories: bool = False
    garmin_approved: bool = False

    @property
    def blocked_sources(self) -> frozenset[str]:
        blocked = {STRAVA}
        if not self.share_whoop:
            blocked.add(WHOOP)
        if not (self.share_garmin and self.garmin_approved):
            blocked.add(GARMIN)
        return frozenset(blocked)


async def load_connection_policy(db, user_id: str, client_id: str | None) -> ConnectionPolicy:
    """The caller's settings for this connection, read with the caller's own token
    (RLS lets a client token read only its own row). Missing row or any error: all off."""
    garmin_approved = bool(settings.GARMIN_MCP_APPROVED)
    if not client_id:
        return ConnectionPolicy(garmin_approved=garmin_approved)

    from app.dependencies import run_supabase_call  # backend/app on PYTHONPATH, see docs/MCP_SERVER.md

    try:
        res = await run_supabase_call(
            lambda: db.table("mcp_connection_settings")
            .select("client_id,share_whoop,share_garmin,share_memories")
            .eq("user_id", user_id)
            .eq("client_id", client_id)
            .execute()
        )
        rows = [r for r in (res.data or []) if isinstance(r, dict) and r.get("client_id") == client_id]
    except Exception:
        logger.warning("[mcp] couldn't read connection settings; sharing only the defaults", exc_info=True)
        rows = []
    if not rows:
        return ConnectionPolicy(garmin_approved=garmin_approved)
    row = rows[0]
    return ConnectionPolicy(
        share_whoop=row.get("share_whoop") is True,
        share_garmin=row.get("share_garmin") is True,
        share_memories=row.get("share_memories") is True,
        garmin_approved=garmin_approved,
    )


async def is_verified_client(db, client_id: str | None) -> bool:
    """Whether client_id is on the admin-curated public.mcp_verified_clients list.

    Matches client_id only: the MCP server never sees a client's redirect URI, so rows
    listed by redirect_uri (including the seeded Claude row) don't count here."""
    if not client_id:
        return False
    from app.dependencies import run_supabase_call  # same import boundary

    try:
        res = await run_supabase_call(
            lambda: db.table("mcp_verified_clients").select("client_id").eq("client_id", client_id).execute()
        )
    except Exception:
        logger.warning("[mcp] couldn't read the verified-client list", exc_info=True)
        return False
    return any(isinstance(r, dict) and r.get("client_id") == client_id for r in (res.data or []))


def workout_providers(row: dict[str, Any]) -> set[str]:
    """Every provider behind a workout row (mirrors public.workout_providers in SQL)."""
    out: set[str] = set()
    for key in ("source", "primary_source"):
        if row.get(key):
            out.add(str(row[key]))
    if row.get("garmin_activity_id") is not None:
        out.add(GARMIN)
    if row.get("strava_activity_id") is not None:
        out.add(STRAVA)
    source_ids = row.get("source_ids")
    if isinstance(source_ids, dict):
        out.update(str(k) for k in source_ids)
    return out


def scrub_result(result: Any, blocked: frozenset[str]) -> Any:
    """Remove formatted items whose `source` is blocked: from lists they're dropped, and
    a blocked object anywhere else becomes `workout_not_found` (formatted workouts carry
    `source` = their primary source)."""

    def is_blocked(item: Any) -> bool:
        return isinstance(item, dict) and item.get("source") in blocked

    if is_blocked(result):
        return dict(WORKOUT_NOT_FOUND)
    if isinstance(result, dict):
        return {k: scrub_result(v, blocked) for k, v in result.items()}
    if isinstance(result, list):
        return [scrub_result(v, blocked) for v in result if not is_blocked(v)]
    return result


def _blocked_workout_ids(db, athlete_id: str, ids: list[str], blocked: frozenset[str]) -> set[str]:
    """The ids among `ids` whose workout has a blocked provider. Raises on query failure."""
    res = (
        db.table("workouts")
        .select(_WORKOUT_PROVENANCE_COLUMNS)
        .eq("athlete_id", athlete_id)
        .in_("id", ids)
        .execute()
    )
    wanted = set(ids)
    return {
        str(r["id"])
        for r in (res.data or [])
        if isinstance(r, dict) and str(r.get("id")) in wanted and workout_providers(r) & blocked
    }


def _redact_biometrics(db, athlete_id: str, result: dict[str, Any], blocked: frozenset[str]) -> dict[str, Any]:
    days = result.get("days")
    if not isinstance(days, list):
        return result
    dates = [d["date"] for d in days if isinstance(d, dict) and d.get("date") and d.get("available") is not False]
    if not dates:
        return result
    res = (
        db.table("biometrics")
        .select("date,metric_sources,hrv_source")
        .eq("athlete_id", athlete_id)
        .in_("date", dates)
        .execute()
    )
    provenance = {str(r.get("date"))[:10]: r for r in (res.data or []) if isinstance(r, dict)}
    out_days = []
    for day in days:
        if not isinstance(day, dict) or day.get("date") not in provenance:
            out_days.append(day)
            continue
        prov = provenance[day["date"]]
        sources = prov.get("metric_sources") if isinstance(prov.get("metric_sources"), dict) else {}
        new_day = dict(day)
        withheld = []
        for field, keys in _BIOMETRIC_FIELD_SOURCES.items():
            if new_day.get(field) is None:
                continue
            src = next((sources[k] for k in keys if sources.get(k)), None)
            if src is None and field == "hrv_rmssd":
                src = prov.get("hrv_source")
            if src in blocked:
                new_day[field] = None
                withheld.append(field)
        if withheld:
            new_day["withheld"] = withheld
        out_days.append(new_day)
    return {**result, "days": out_days}


Handler = Callable[[dict[str, Any], str, Any], dict[str, Any]]


def guard_handler(tool_name: str, handler: Handler | None, policy: ConnectionPolicy) -> Handler | None:
    """Wrap a TOOL_HANDLERS entry so it honours this connection's policy: refuse
    memories unless shared, refuse workouts with a blocked provider, redact biometrics
    fields from blocked providers, and scrub blocked items from the result."""
    if handler is None:
        return None
    blocked = policy.blocked_sources

    def guarded(args: dict[str, Any], athlete_id: str, db) -> dict[str, Any]:
        if tool_name == "list_memories" and not policy.share_memories:
            return dict(MEMORIES_NOT_SHARED)

        id_keys = _WORKOUT_ID_ARGS.get(tool_name, ())
        if tool_name == "get_workout_streams_window" and not args.get("workout_id"):
            # Resolved by date/sport inside the handler, and the stream result carries no
            # source: resolve it here so the provider check below sees the id.
            from app.services.coach_workout_data import resolve_workout_row  # same import boundary

            row = resolve_workout_row(db, athlete_id, args)
            if not row:
                return dict(WORKOUT_NOT_FOUND)
            args = {**args, "workout_id": str(row["id"])}
        ids = [str(args[k]) for k in id_keys if args.get(k)]
        if ids:
            try:
                if _blocked_workout_ids(db, athlete_id, ids, blocked):
                    return dict(WORKOUT_NOT_FOUND)
            except Exception:
                # e.g. an id that isn't a uuid (Postgres 22P02): fail closed, and answer
                # the way the handler would for an unknown workout.
                logger.info("[mcp] workout provenance check failed tool=%s", tool_name, exc_info=True)
                return dict(WORKOUT_NOT_FOUND)

        result = handler(args, athlete_id, db)
        if tool_name == "get_biometrics_for_dates" and isinstance(result, dict):
            result = _redact_biometrics(db, athlete_id, result, blocked)
        return scrub_result(result, blocked)

    return guarded
