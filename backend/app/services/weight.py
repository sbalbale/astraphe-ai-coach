"""
Weigh-ins (table ``weigh_ins``) and the one-per-day ``biometrics.weight_kg`` derived
from them. See supabase/migrations/20261109100000_weigh_ins.sql for how daily weights
written elsewhere become weigh-ins.
"""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

TABLE = "weigh_ins"
# Which weigh-in sets the day's weight when a day has several (same order as
# processing._BIOMETRIC_FIELD_SOURCES["weight_kg"]); the latest wins within a source.
DAILY_SOURCE_PRIORITY = ("manual", "garmin", "whoop", "healthkit", "intervals_icu")
WEIGHT_RANGE_KG = (20.0, 350.0)
HISTORY_DAYS = 365
# Set on rows written from Garmin's official API (garmin_official.API_MARKER).
GARMIN_API_MARKER = "via_garmin_api"


def _parse_ts(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:  # expected: unparseable timestamp reads as missing
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def valid_weight(kg: Any) -> float | None:
    try:
        v = round(float(kg), 2)
    except (TypeError, ValueError):  # expected: non-numeric weight is invalid
        return None
    return v if WEIGHT_RANGE_KG[0] <= v <= WEIGHT_RANGE_KG[1] else None


# ---- daily value ----------------------------------------------------------


def _source_rank(source: str | None) -> int:
    try:
        return DAILY_SOURCE_PRIORITY.index(source or "")
    except ValueError:  # expected: unknown source ranks last
        return len(DAILY_SOURCE_PRIORITY)


def pick_daily(weigh_ins: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The weigh-in that stands for its day: best source, then the latest."""
    live = [w for w in weigh_ins if not w.get("deleted_at")]
    if not live:
        return None
    latest_first = sorted(live, key=lambda w: str(w.get("measured_at") or ""), reverse=True)
    return min(latest_first, key=lambda w: _source_rank(w.get("source")))


def refresh_daily_weight(db: Any, athlete_id: str, day: date) -> float | None:
    """
    Set biometrics.weight_kg for `day` from its weigh-ins. With none left, it's cleared
    only when it came from a weigh-in that was deleted: a device weight with no
    weigh-in behind it (the trigger skips a device repeating its previous value) stays.
    """
    from app.services.processing import _upsert_biometrics_sync

    res = (
        db.table(TABLE).select("weight_kg, source, measured_at, deleted_at, via_garmin_api")
        .eq("athlete_id", athlete_id).eq("date", day.isoformat()).execute()
    )
    day_rows = (res.data if res else None) or []
    best = pick_daily(day_rows)
    cur = (
        db.table("biometrics").select("weight_kg, metric_sources")
        .eq("athlete_id", athlete_id).eq("date", day.isoformat()).limit(1).execute()
    )
    row = ((cur.data if cur else None) or [None])[0]
    sources = dict((row or {}).get("metric_sources") or {})
    if best is None:
        deleted_sources = {w.get("source") for w in day_rows if w.get("deleted_at")}
        if row and row.get("weight_kg") is not None and sources.get("weight_kg", "manual") in deleted_sources:
            sources.pop("weight_kg", None)
            db.table("biometrics").update({"weight_kg": None, "metric_sources": sources}).eq(
                "athlete_id", athlete_id
            ).eq("date", day.isoformat()).execute()
        return None
    kg = round(float(best["weight_kg"]), 2)
    sources["weight_kg"] = best.get("source") or "manual"
    daily = {"athlete_id": athlete_id, "date": day.isoformat(), "weight_kg": kg, "metric_sources": sources}
    if best.get("source") == "garmin" and best.get(GARMIN_API_MARKER):
        # The day's weight now comes from Garmin's official API: mark the biometrics row
        # where the value is written, so a Garmin disconnect clears it (the purge goes by
        # this marker only). Never unset here: other Garmin API values may share the row.
        daily[GARMIN_API_MARKER] = True
    _upsert_biometrics_sync(db, daily)
    return kg


# ---- app actions -----------------------------------------------------------


def _offset_min(db: Any, athlete_id: str) -> int:
    from app.services.time_utils import fetch_athlete_timezone_offset_min

    return fetch_athlete_timezone_offset_min(db, athlete_id)


def log_weigh_in(
    db: Any, athlete_id: str, weight_kg: float, day: date | None = None,
    body_fat_pct: float | None = None, now: datetime | None = None,
) -> dict[str, Any]:
    """
    A weigh-in the athlete logged in the app. Today's is stamped now; an earlier day's
    has no real time (shown as just the date).
    """
    now = now or datetime.now(timezone.utc)
    offset = _offset_min(db, athlete_id)
    local_today = (now + timedelta(minutes=offset)).date()
    day = day or local_today
    if day == local_today:
        measured_at, time_known = now, True
    else:
        noon_local = datetime(day.year, day.month, day.day, 12, tzinfo=timezone(timedelta(minutes=offset)))
        measured_at, time_known = noon_local.astimezone(timezone.utc), False
    row = {
        "athlete_id": athlete_id,
        "date": day.isoformat(),
        "measured_at": measured_at.isoformat(),
        "weight_kg": weight_kg,
        "body_fat_pct": body_fat_pct,
        "source": "manual",
        "external_id": f"app:{uuid.uuid4()}",
        "time_known": time_known,
    }
    res = db.table(TABLE).insert(row).execute()
    saved = ((res.data if res else None) or [row])[0]
    refresh_daily_weight(db, athlete_id, day)
    return saved


def set_deleted(db: Any, athlete_id: str, weigh_in_id: str, deleted: bool) -> dict[str, Any] | None:
    """Soft-delete (or restore) a weigh-in and recompute its day. None if not found."""
    res = (
        db.table(TABLE).select("id, date").eq("athlete_id", athlete_id).eq("id", weigh_in_id)
        .limit(1).execute()
    )
    row = ((res.data if res else None) or [None])[0]
    if not row:
        return None
    stamp = datetime.now(timezone.utc).isoformat() if deleted else None
    db.table(TABLE).update({"deleted_at": stamp}).eq("athlete_id", athlete_id).eq("id", weigh_in_id).execute()
    refresh_daily_weight(db, athlete_id, date.fromisoformat(str(row["date"])[:10]))
    return row


def set_goal(db: Any, athlete_id: str, goal_kg: float | None) -> None:
    db.table("athletes").update({"goal_weight_kg": goal_kg}).eq("id", athlete_id).execute()


def weight_payload(db: Any, athlete_id: str, today: date) -> dict[str, Any]:
    """GET /v1/weight: the last year of weigh-ins (oldest first) plus goal and FTP."""
    since = (today - timedelta(days=HISTORY_DAYS + 1)).isoformat()
    res = (
        db.table(TABLE)
        .select("id, date, measured_at, weight_kg, body_fat_pct, source, time_known")
        .eq("athlete_id", athlete_id).gte("date", since).is_("deleted_at", "null")
        # Newest first so a cap drops the oldest, not the latest; flipped back below.
        .order("measured_at", desc=True).limit(2000).execute()
    )
    rows = list(reversed((res.data if res else None) or []))
    athlete = (
        db.table("athletes").select("goal_weight_kg, ftp_watts, measurement_units")
        .eq("id", athlete_id).maybe_single().execute()
    )
    a = (athlete.data if athlete else None) or {}
    entries = []
    for r in rows:
        ts = _parse_ts(r.get("measured_at"))
        if ts is None:
            continue
        entries.append({
            "id": r["id"],
            "date": str(r["date"])[:10],
            "measured_at": _iso_z(ts),
            "weight_kg": float(r["weight_kg"]),
            "body_fat_pct": float(r["body_fat_pct"]) if r.get("body_fat_pct") is not None else None,
            "source": r.get("source"),
            "time_known": bool(r.get("time_known")),
        })
    goal = a.get("goal_weight_kg")
    return {
        "today": today.isoformat(),
        "entries": entries,
        "goal_weight_kg": float(goal) if goal is not None else None,
        "ftp_watts": a.get("ftp_watts"),
        "measurement_units": a.get("measurement_units"),
    }


# ---- Garmin ----------------------------------------------------------------


def parse_garmin_weigh_ins(payload: dict[str, Any] | None) -> list[dict[str, Any]]:
    """``get_weigh_ins`` response -> weigh-in rows (no athlete id). Grams -> kg."""
    out: list[dict[str, Any]] = []
    for day in (payload or {}).get("dailyWeightSummaries") or []:
        for m in (day or {}).get("allWeightMetrics") or []:
            if not isinstance(m, dict) or m.get("samplePk") is None:
                continue
            kg = valid_weight((m.get("weight") or 0) / 1000.0)
            ts_ms = m.get("timestampGMT") or m.get("date")
            cal = m.get("calendarDate") or day.get("summaryDate")
            if kg is None or not ts_ms or not cal:
                continue
            try:
                measured = datetime.fromtimestamp(float(ts_ms) / 1000.0, tz=timezone.utc)
                d = date.fromisoformat(str(cal)[:10])
            except (TypeError, ValueError, OverflowError, OSError):  # expected: skip malformed reading
                continue
            fat = m.get("bodyFat")
            try:
                fat = round(float(fat), 1) if fat is not None and 2 <= float(fat) <= 75 else None
            except (TypeError, ValueError):  # expected: body fat is optional
                fat = None
            out.append({
                "date": d.isoformat(),
                "measured_at": measured.isoformat(),
                "weight_kg": kg,
                "body_fat_pct": fat,
                "source": "garmin",
                "external_id": str(m["samplePk"]),
                "time_known": True,
            })
    return out


def _reuse_stored_garmin_ids(db: Any, athlete_id: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    The same Garmin weigh-in reaches us with two ids: the Garmin Connect poll keys it by
    ``samplePk``, the official API by ``official:<summaryId>``. An incoming row whose
    measured instant (within a second) matches a stored Garmin weigh-in with another id takes
    that id, so it updates the stored row instead of adding a duplicate while both paths run.
    Best effort: on a failed read the rows go in unchanged.
    """
    wanted = [(r, _parse_ts(r.get("measured_at"))) for r in rows]
    instants = [ts for _r, ts in wanted if ts is not None]
    if not instants:
        return rows
    try:
        res = (
            db.table(TABLE).select("external_id,measured_at").eq("athlete_id", athlete_id).eq("source", "garmin")
            .gte("measured_at", (min(instants) - timedelta(seconds=1)).isoformat())
            .lte("measured_at", (max(instants) + timedelta(seconds=1)).isoformat())
            .execute()
        )
        stored = [s for s in ((res.data if res else None) or []) if isinstance(s, dict)]
    except Exception:  # noqa: BLE001 - dedupe is best effort; the upsert still runs
        logger.warning("[weight] stored Garmin weigh-in read failed athlete_id=%s", athlete_id, exc_info=True)
        return rows
    stored_ts = [
        (str(s["external_id"]), ts)
        for s in stored
        if s.get("external_id") and not str(s["external_id"]).startswith("daily:")
        and (ts := _parse_ts(s.get("measured_at"))) is not None
    ]
    out: list[dict[str, Any]] = []
    for row, ts in wanted:
        if ts is not None:
            match = next(
                (ext for ext, sts in stored_ts if abs((sts - ts).total_seconds()) <= 1 and ext != row.get("external_id")),
                None,
            )
            if match is not None and not any(ext == row.get("external_id") for ext, _ in stored_ts):
                row = {**row, "external_id": match}
        out.append(row)
    return out


def save_garmin_weigh_ins(db: Any, athlete_id: str, rows: list[dict[str, Any]]) -> int:
    """
    Upsert Garmin weigh-ins. deleted_at isn't in the payload, so a re-sync never
    restores one the athlete deleted. A real Garmin weigh-in replaces the time-less
    'daily:' copy the trigger made of the same day's Garmin weight; when the athlete
    had deleted that copy, the real one arrives deleted too.
    """
    if not rows:
        return 0
    rows = _reuse_stored_garmin_ids(db, athlete_id, rows)
    days = sorted({r["date"] for r in rows})
    gone = (
        db.table(TABLE).select("date").eq("athlete_id", athlete_id).eq("source", "garmin")
        .like("external_id", "daily:%").not_.is_("deleted_at", "null").in_("date", days).execute()
    )
    dismissed_days = {str(r["date"])[:10] for r in ((gone.data if gone else None) or [])}
    now = datetime.now(timezone.utc).isoformat()
    live = [{**r, "athlete_id": athlete_id} for r in rows if r["date"] not in dismissed_days]
    dismissed = [{**r, "athlete_id": athlete_id, "deleted_at": now} for r in rows if r["date"] in dismissed_days]
    for batch in (live, dismissed):
        if batch:
            db.table(TABLE).upsert(batch, on_conflict="athlete_id,source,external_id").execute()
    for d in days:
        db.table(TABLE).delete().eq("athlete_id", athlete_id).eq("source", "garmin").eq("date", d).like(
            "external_id", "daily:%"
        ).execute()
        refresh_daily_weight(db, athlete_id, date.fromisoformat(d))
    return len(rows)
