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

Derived data counts too: a number computed from a blocked provider's data is withheld like
the data itself. Biometrics scores (labelled "astraphe" by processing) are checked against
their inputs on the same row and, in the database, against every input window they read
(public.mcp_score_inputs_blocked: baselines, sleep debt, prior training load, the day's
workouts and all-day heart rate), because RLS hides blocked rows from the client token.
Training load is rebuilt from the allowed workouts only, workout summaries are re-totalled
without blocked workouts, and simulate_training_impact refuses while recent load (120
days) includes blocked ones (public.mcp_load_blocked_since) and otherwise projects from the
allowed workouts. The server also asks public.mcp_load_history_hidden() whether any blocked
workouts exist. Every check fails closed.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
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
LOAD_NOT_SHARED = {
    "error": "data_not_shared",
    "message": (
        "Recent training load includes workouts from a provider that isn't shared with this app. "
        "The athlete can turn sharing on in Astraphe AI: Profile > Connected AI apps "
        "(Garmin sharing also needs Garmin's approval)."
    ),
}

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

# biometrics.metric_sources keys for the night's sleep (processing.py's update loop).
_SLEEP_INPUT_KEYS = (
    "sleep_duration_min", "sleep_in_bed_min", "sleep_deep_pct", "sleep_rem_pct",
    "sleep_light_pct", "sleep_awake_pct", "sleep_bedtime", "sleep_wakeup",
)
_RECOVERY_INPUT_KEYS = ("hrv_rmssd", "resting_hr", *_SLEEP_INPUT_KEYS)
# Computed scores -> metric_sources keys of the same row they're computed from. Their other
# inputs (other days, workouts, all-day HR) are checked by public.mcp_score_inputs_blocked.
_SCORE_INPUT_KEYS: dict[str, tuple[str, ...]] = {
    "sleep_score": _SLEEP_INPUT_KEYS,
    "recovery_score": _RECOVERY_INPUT_KEYS,
    "readiness_score": (*_RECOVERY_INPUT_KEYS, "skin_temp", "skin_temp_deviation_c"),
    "strain_score": (),
}
# Days of workout history behind simulate_training_impact's projection.
_WORKLOAD_DAYS = 120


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


def _parse_ts(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _load_history_hidden(db) -> bool:
    """public.mcp_load_history_hidden(): whether any of the athlete's workouts has a
    provider blocked for this connection. RLS hides those workouts from a client token, so
    a plain workouts query can't find them. Fails closed (True) if the call fails."""
    try:
        res = db.rpc("mcp_load_history_hidden", {}).execute()
    except Exception:
        logger.info("[mcp] mcp_load_history_hidden failed; treating load history as hidden", exc_info=True)
        return True
    data = res.data if res is not None else None
    if isinstance(data, list) and len(data) == 1:
        data = data[0]
    return data is True


def _fetch_workouts(db, athlete_id: str, columns: str, *, since: datetime | None, until: datetime | None):
    """Every workout row (paged) started in [since, until), oldest first. Raises on failure.
    The range is enforced here too, not only in the query."""
    from app.services.processing import _fetch_all_rows  # same import boundary

    def build():
        q = db.table("workouts").select(columns).eq("athlete_id", athlete_id)
        if since is not None:
            q = q.gte("started_at", since.isoformat())
        if until is not None:
            q = q.lt("started_at", until.isoformat())
        return q.order("started_at")

    out = []
    for r in _fetch_all_rows(build):
        if not isinstance(r, dict):
            continue
        ts = _parse_ts(r.get("started_at"))
        if ts is None or (since is not None and ts < since) or (until is not None and ts >= until):
            continue
        out.append(r)
    return out


_SCORE_RPC_FLAGS: dict[str, str] = {
    "sleep_score": "sleep_blocked",
    "recovery_score": "recovery_blocked",
    "readiness_score": "readiness_blocked",
    "strain_score": "strain_blocked",
}


def _scores_with_blocked_inputs(db, dates: list[date], blocked: frozenset[str]) -> dict[date, set[str]]:
    """Per day, the score fields any of whose inputs could come from a blocked provider,
    from public.mcp_score_inputs_blocked() (20270101200300). The check has to run in the
    database: RLS hides blocked rows (workouts, all-day heart rate, sleep, biometrics) from
    this token, and the scores read windows reaching back weeks (HRV / resting HR baselines,
    sleep debt) or the whole workout history (CTL / ATL). The function also treats this
    server's `blocked` as blocked, so it can only widen the check.

    Fails closed: an error, an unexpected answer, a day missing from it or any flag that
    isn't exactly false withholds."""
    everything = {d: set(_SCORE_RPC_FLAGS) for d in dates}
    try:
        res = db.rpc(
            "mcp_score_inputs_blocked",
            {"p_dates": [d.isoformat() for d in dates], "p_blocked": sorted(blocked)},
        ).execute()
    except Exception:
        logger.info("[mcp] mcp_score_inputs_blocked failed; withholding scores", exc_info=True)
        return everything
    rows = res.data if res is not None else None
    if not isinstance(rows, list):
        return everything
    out = dict(everything)
    for r in rows:
        if not isinstance(r, dict):
            continue
        try:
            day = date.fromisoformat(str(r.get("day"))[:10])
        except ValueError:
            continue
        if day in out:
            out[day] = {field for field, flag in _SCORE_RPC_FLAGS.items() if r.get(flag) is not False}
    return out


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

    # Every input window behind the scores, checked server-side, for the days that have one.
    score_dates = sorted(
        {
            date.fromisoformat(d["date"])
            for d in days
            if isinstance(d, dict) and d.get("date") in dates
            and any(d.get(field) is not None for field in _SCORE_RPC_FLAGS)
        }
    )
    scores_blocked = _scores_with_blocked_inputs(db, score_dates, blocked) if score_dates else {}

    out_days = []
    for day in days:
        if not isinstance(day, dict) or day.get("date") not in dates:
            out_days.append(day)
            continue
        prov = provenance.get(day["date"], {})
        sources = prov.get("metric_sources") if isinstance(prov.get("metric_sources"), dict) else {}

        def source_of(key: str) -> Any:
            src = sources.get(key)
            if not src and key == "hrv_rmssd":
                src = prov.get("hrv_source")  # legacy provenance for HRV
            return src

        day_date = date.fromisoformat(day["date"])
        new_day = dict(day)
        withheld = []
        for field, keys in _BIOMETRIC_FIELD_SOURCES.items():
            if new_day.get(field) is None:
                continue
            src = next((source_of(k) for k in keys if source_of(k)), None)
            providers = {src} if src else set()
            providers.update(source_of(k) for k in _SCORE_INPUT_KEYS.get(field, ()) if source_of(k))
            if providers & blocked or field in scores_blocked.get(day_date, ()):
                new_day[field] = None
                withheld.append(field)
        if withheld:
            new_day["withheld"] = withheld
        out_days.append(new_day)
    return {**result, "days": out_days}


# CTL's 42-day time constant: after a year a missing start contributes < 0.02%.
_PMC_WARMUP_DAYS = 365


def _training_load_without_blocked(
    db, athlete_id: str, result: dict[str, Any], blocked: frozenset[str]
) -> dict[str, Any]:
    """get_training_load_series with the PMC rebuilt from allowed workouts only, when any
    workout up to end_date has a blocked provider (tss_history sums every workout). Mirrors
    processing._recalculate_tss_history's full rebuild. Raises on query failure."""
    days = [str(r.get("date")) for r in (result.get("series") or []) if isinstance(r, dict) and r.get("date")]
    start_raw = result.get("start_date") or (min(days) if days else None)
    end_raw = result.get("end_date") or (max(days) if days else None)
    if not start_raw or not end_raw:
        return result  # no range and no rows: nothing that could carry blocked load
    start = date.fromisoformat(str(start_raw)[:10])
    end = date.fromisoformat(str(end_raw)[:10])
    series = _allowed_pmc_series(db, athlete_id, start, end, blocked, only_if_needed=True)
    if series is None:
        return result
    return {**result, "count": len(series), "series": series}


def _allowed_pmc_series(
    db, athlete_id: str, start: date, end: date, blocked: frozenset[str], *, only_if_needed: bool = False
) -> list[dict[str, Any]] | None:
    """Daily ``{date, daily_tss, ctl, atl, tsb}`` for [start, end], rebuilt from the
    workouts this connection may see (blocked providers left out). ``only_if_needed``:
    None when nothing was left out (tss_history can be used as is). Raises on query
    failure."""
    import numpy as np

    from app.services.algorithms import compute_atl, compute_ctl  # same import boundary
    from app.services.processing import _PMC_WORKOUT_COLUMNS, _pmc_daily_tss
    from app.services.time_utils import fetch_athlete_timezone_offset_min

    columns = ",".join(
        dict.fromkeys(c.strip() for c in f"{_WORKOUT_PROVENANCE_COLUMNS},{_PMC_WORKOUT_COLUMNS}".split(","))
    )
    until = datetime(end.year, end.month, end.day, tzinfo=timezone.utc) + timedelta(days=2)
    # Bounded: CTL/ATL forget older load (42-/7-day constants), so a warm-up of
    # _PMC_WARMUP_DAYS before start_date reproduces the series without paging through the
    # athlete's whole history on every call.
    since = datetime(start.year, start.month, start.day, tzinfo=timezone.utc) - timedelta(days=_PMC_WARMUP_DAYS)
    rows = _fetch_workouts(db, athlete_id, columns, since=since, until=until)
    allowed = [r for r in rows if not (workout_providers(r) & blocked)]
    if only_if_needed and len(allowed) == len(rows) and not _load_history_hidden(db):
        return None

    offset = fetch_athlete_timezone_offset_min(db, athlete_id)
    daily_tss = _pmc_daily_tss(allowed, offset)
    series: list[dict[str, Any]] = []
    if daily_tss:
        first = min(daily_tss)
        today_local = (datetime.now(timezone.utc) + timedelta(minutes=offset or 0)).date()
        last = max(max(daily_tss), today_local)
        n_days = (last - first).days + 1
        tss = np.array([daily_tss.get(first + timedelta(days=i), 0.0) for i in range(n_days)])
        ctl, atl = compute_ctl(tss), compute_atl(tss)
        for i in range(n_days):
            day = first + timedelta(days=i)
            if start <= day <= end:
                series.append(
                    {
                        "date": day.isoformat(),
                        "daily_tss": round(float(tss[i]), 2),
                        "ctl": round(float(ctl[i]), 2),
                        "atl": round(float(atl[i]), 2),
                        "tsb": round(float(ctl[i] - atl[i]), 2),
                    }
                )
    return series


def _summary_without_blocked(
    db, athlete_id: str, args: dict[str, Any], result: dict[str, Any], blocked: frozenset[str]
) -> dict[str, Any]:
    """summarize_workouts re-totalled without workouts that have a blocked provider (same
    rows and formulas as the handler). Raises on query failure."""
    from app.services.coach_workout_data import (  # same import boundary
        SUMMARIZE_WORKOUTS_MAX,
        _compact_list_row,
        _duration_secs,
        query_workouts,
    )

    rows = query_workouts(
        db,
        athlete_id,
        start_date=date.fromisoformat(str(result["start_date"])),
        end_date=date.fromisoformat(str(result["end_date"])),
        sport=str(args["sport"]) if args.get("sport") else None,
        limit=SUMMARIZE_WORKOUTS_MAX,
    )
    # The list columns lack garmin_activity_id: look provenance up by id as well.
    blocked_ids = {str(r.get("id")) for r in rows if workout_providers(r) & blocked}
    ids = [str(r["id"]) for r in rows if r.get("id")]
    if ids:
        blocked_ids |= _blocked_workout_ids(db, athlete_id, ids, blocked)
    if not blocked_ids:
        return result
    kept = [r for r in rows if str(r.get("id")) not in blocked_ids]

    total_tss = 0.0
    total_min = 0.0
    sport_mix: dict[str, int] = {}
    hardest: dict[str, Any] | None = None
    hardest_tss = -1.0
    for row in kept:
        tss = float(row.get("tss") or 0)
        total_tss += tss
        total_min += (_duration_secs(row) or 0) / 60.0
        sport = str(row.get("sport") or "other")
        sport_mix[sport] = sport_mix.get(sport, 0) + 1
        if tss > hardest_tss:
            hardest_tss = tss
            hardest = _compact_list_row(row)
    return {
        **result,
        "workout_count": len(kept),
        "total_tss": round(total_tss, 1),
        "total_hours": round(total_min / 60.0, 2),
        "sport_mix": sport_mix,
        "hardest_session": hardest,
    }


def _recent_load_blocked(db, blocked: frozenset[str]) -> bool:
    """Whether a workout from the last 120 days (+ a day of time-zone slack; the span
    simulate_training_impact projects from) has a blocked provider. RLS hides blocked
    workouts from this token, so the check runs in the database:
    public.mcp_load_blocked_since() (20270101200300), which also treats this server's
    ``blocked`` as blocked. Fails closed: an error or any answer other than false is True."""
    since = datetime.now(timezone.utc) - timedelta(days=_WORKLOAD_DAYS + 2)
    try:
        res = db.rpc(
            "mcp_load_blocked_since", {"p_since": since.isoformat(), "p_blocked": sorted(blocked)}
        ).execute()
    except Exception:
        logger.info("[mcp] mcp_load_blocked_since failed; treating recent load as blocked", exc_info=True)
        return True
    data = res.data if res is not None else None
    if isinstance(data, list) and len(data) == 1:
        data = data[0]
    return data is not False


def _simulate_without_blocked(
    db, args: dict[str, Any], athlete_id: str, blocked: frozenset[str]
) -> dict[str, Any] | None:
    """simulate_training_impact when the recent load is clean but older workouts from a
    blocked provider exist: RLS then hides all of tss_history (its CTL / ATL carry those
    workouts), so project from a PMC rebuilt from the workouts this connection may see.
    None when tss_history is visible (the handler's own answer stands). Raises on query
    failure."""
    if not _load_history_hidden(db):
        return None
    from app.services.coach_tools import handle_simulate_training_impact  # same import boundary
    from app.services.time_utils import athlete_local_date

    today = athlete_local_date(db, athlete_id)
    rows = _allowed_pmc_series(
        db, athlete_id, today - timedelta(days=_WORKLOAD_DAYS), today - timedelta(days=1), blocked
    ) or []
    return handle_simulate_training_impact(args, athlete_id=athlete_id, db=db, tss_rows=rows)


Handler = Callable[[dict[str, Any], str, Any], dict[str, Any]]


def guard_handler(tool_name: str, handler: Handler | None, policy: ConnectionPolicy) -> Handler | None:
    """Wrap a TOOL_HANDLERS entry so it honours this connection's policy: refuse
    memories unless shared, refuse workouts with a blocked provider, redact biometrics
    fields from (or computed from) blocked providers, keep blocked workouts out of
    training load, summaries and load projections, and scrub blocked items from the result."""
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
        if isinstance(result, dict) and not result.get("error"):
            if tool_name == "get_biometrics_for_dates":
                result = _redact_biometrics(db, athlete_id, result, blocked)
            elif tool_name == "get_training_load_series":
                try:
                    result = _training_load_without_blocked(db, athlete_id, result, blocked)
                except Exception:
                    logger.info("[mcp] training load rebuild failed", exc_info=True)
                    return {"error": "tss_history_query_failed"}
            elif tool_name == "summarize_workouts" and result.get("workout_count"):
                try:
                    result = _summary_without_blocked(db, athlete_id, args, result, blocked)
                except Exception:
                    logger.info("[mcp] workout summary provenance check failed", exc_info=True)
                    return {"error": "workout_query_failed"}
            elif tool_name == "simulate_training_impact":
                try:
                    if _recent_load_blocked(db, blocked):
                        return dict(LOAD_NOT_SHARED)
                    rebuilt = _simulate_without_blocked(db, args, athlete_id, blocked)
                    if rebuilt is not None:
                        result = rebuilt
                except Exception:
                    logger.info("[mcp] recent load provenance check failed", exc_info=True)
                    return dict(LOAD_NOT_SHARED)
        return scrub_result(result, blocked)

    return guarded
