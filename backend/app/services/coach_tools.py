"""
Gemini function-calling tool schemas and handlers for the Astraphe AI agentic coach.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import date, timedelta
from collections.abc import Iterable
from typing import Any, Callable

import httpx
import numpy as np
from google.genai import types
from supabase import Client

from app.config import settings
from app.services.algorithms import compute_atl, compute_ctl
from app.services import coach_workout_data as workout_data
from app.services import identifier_scrub, session_reference
from app.services.planned_tss_rates import DEFAULT_GYM_TSS_PER_HOUR, gym_rate_for, is_gym_sport
from app.services.text_format import normalize_markdown_notes
from app.services.time_utils import athlete_local_date
from app.services.tool_errors import tool_error

logger = logging.getLogger(__name__)

# Zone-derived intensity factors for TSS estimation (IF^2 * duration_h * 100)
ZONE_IF: dict[str, float] = {
    "Recovery": 0.55,
    "Endurance": 0.70,
    "Tempo": 0.85,
    "Threshold": 0.97,
    "VO2Max": 1.10,
}

FOCUS_ZONES = tuple(ZONE_IF.keys())

# Intensity factor per HR zone number (Z1..Z5), same scale as ZONE_IF and the app's plan editor.
_ZONE_NUMBER_IF = (0.0, 0.55, 0.70, 0.85, 0.97, 1.10)

# Strength / mobility are priced per hour from the athlete's own history
# (planned_tss_rates.gym_tss_per_hour): actual TSS is HR-only (no neuromuscular multiplier;
# that is strain-only) and lifting sits mostly below zone 1. No published planned-TSS value for
# strength fits an HR-based TSS (Friel's RPE x 10 or 50-70/h include muscular load HR TSS
# doesn't count). Without enough history: DEFAULT_GYM_TSS_PER_HOUR (14/h, IF ~0.374).


def planned_tss(
    structure: Any, duration_minutes: Any, focus_zone: Any, sport: Any = None, gym_rate: float | None = None
) -> float:
    """Planned TSS from the session's blocks, the way the app's plan editor estimates it:
    each block's (minutes / 60) x IF^2 x 100, with IF its %FTP target, else its HR zone, else the
    session's focus zone. Without blocks, the whole duration at the focus zone. Strength /
    mobility: hours x `gym_rate` (the athlete's TSS per hour; DEFAULT_GYM_TSS_PER_HOUR if None).

    (It used to be the whole duration at one fixed IF per focus zone, and never recomputed when
    the coach edited a session: a 60-min 55% / 65% FTP ride kept the 73 TSS of its original
    90-min version instead of ~39.)"""
    if is_gym_sport(sport):
        try:
            mins = float(duration_minutes or 0) or float(blocks_total_minutes(structure) if isinstance(structure, list) else 0)
        except (TypeError, ValueError):  # expected: bad duration, treat as 0
            mins = 0.0
        rate = DEFAULT_GYM_TSS_PER_HOUR if gym_rate is None else max(float(gym_rate), 0.0)
        return round((max(mins, 0.0) / 60.0) * rate, 1)
    fallback = ZONE_IF.get(str(focus_zone or ""), ZONE_IF["Endurance"])
    total = 0.0
    counted = 0.0
    for b in structure if isinstance(structure, list) else []:
        if not isinstance(b, dict):
            continue
        try:
            mins = float(b.get("duration_minutes") or 0)
        except (TypeError, ValueError):  # expected: skip block with bad duration
            continue
        if mins <= 0:
            continue
        pct = b.get("target_power_percent_ftp")
        zone = b.get("target_hr_zone")
        if isinstance(pct, (int, float)) and not isinstance(pct, bool) and pct > 0:
            intensity = float(pct) / 100.0
        elif isinstance(zone, (int, float)) and not isinstance(zone, bool) and 1 <= int(zone) <= 5:
            intensity = _ZONE_NUMBER_IF[int(zone)]
        else:
            intensity = fallback
        total += (mins / 60.0) * intensity * intensity * 100.0
        counted += mins
    if counted > 0:
        return round(total, 1)
    try:
        dur = float(duration_minutes or 0)
    except (TypeError, ValueError):  # expected: bad duration, treat as 0
        dur = 0.0
    return round((dur / 60.0) * fallback * fallback * 100.0, 1)
DEFAULT_SPORT = "other"


def _parse_iso_date(s: str) -> date:
    if not s or not str(s).strip():
        raise ValueError("date is required")
    return date.fromisoformat(str(s).strip()[:10])


def _safe_float(v: Any) -> float | None:
    try:
        if v is None:
            return None
        return float(v)
    except (TypeError, ValueError):  # expected: coercion helper
        return None


def _safe_int(v: Any) -> int | None:
    try:
        if v is None:
            return None
        return int(v)
    except (TypeError, ValueError):  # expected: coercion helper
        return None


def _fetch_tss_history_rows(
    db: Client,
    athlete_id: str,
    days_back: int = 120,
    today: date | None = None,
) -> list[dict[str, Any]]:
    local_today = today or athlete_local_date(db, athlete_id)
    start = (local_today - timedelta(days=days_back)).isoformat()
    try:
        from app.services.processing import fetch_rows_newest_first

        return fetch_rows_newest_first(
            lambda: db.table("tss_history").select("date,daily_tss,ctl,atl").eq("athlete_id", athlete_id).gte("date", start),
            "date",
        )
    except Exception:
        logger.warning("[coach_tools] tss_history query failed", exc_info=True)
        return [{"_error": "tss_history_query_failed"}]


def handle_simulate_training_impact(
    args: dict[str, Any],
    *,
    athlete_id: str,
    db: Client,
    tss_rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Project CTL/ATL/TSB on target_date after applying target_tss on today's calendar date.

    ``tss_rows``: daily ``{date, daily_tss, ctl, atl}`` rows to project from instead of
    tss_history (the MCP server passes a PMC rebuilt from the workouts a connected app may
    see, when tss_history is hidden from it).
    """
    try:
        target_tss = int(args.get("target_tss", 0))
    except (TypeError, ValueError):  # expected: invalid tool arg, reported to the model
        return {"error": "target_tss must be an integer"}
    if target_tss < 0:
        return {"error": "target_tss must be non-negative"}

    try:
        target_date = _parse_iso_date(str(args.get("target_date", "")))
    except ValueError as e:  # expected: invalid tool arg, reported to the model
        return {"error": f"invalid target_date: {e}"}

    today = athlete_local_date(db, athlete_id)
    if target_date < today:
        return {"error": "target_date must be today or in the future"}

    rows = tss_rows if tss_rows is not None else _fetch_tss_history_rows(db, athlete_id, today=today)
    if rows and isinstance(rows[0], dict) and rows[0].get("_error"):
        return {"error": rows[0]["_error"]}

    by_day: dict[date, float] = {}
    # Stored CTL/ATL for the latest day before today: project from these so the
    # answer agrees with the CTL the athlete sees (re-running the EWMA over 120 days
    # with a fresh seed drifts from the stored all-history value).
    anchor: tuple[date, float, float] | None = None
    for r in rows:
        try:
            rd = date.fromisoformat(str(r.get("date"))[:10])
        except (TypeError, ValueError):  # expected: skip row with bad date
            continue
        c, a = _safe_float(r.get("ctl")), _safe_float(r.get("atl"))
        if rd < today and c is not None and a is not None and (anchor is None or rd > anchor[0]):
            anchor = (rd, float(c), float(a))
    for r in rows:
        d_raw = r.get("date")
        if not d_raw:
            continue
        try:
            d = date.fromisoformat(str(d_raw)[:10])
        except ValueError:  # expected: skip row with bad date
            continue
        v = _safe_float(r.get("daily_tss"))
        by_day[d] = float(v or 0.0)

    # Build contiguous calendar from (today - 119d) through target_date
    window_start = today - timedelta(days=119)
    start = min(window_start, today)
    # If we have older history inside rows, extend start backward minimally
    if by_day:
        earliest = min(by_day.keys())
        start = min(start, earliest)

    dates: list[date] = []
    cur = start
    while cur <= target_date:
        dates.append(cur)
        cur += timedelta(days=1)

    tss_series: list[float] = []
    for d in dates:
        if d < today:
            tss_series.append(float(by_day.get(d, 0.0)))
        elif d == today:
            tss_series.append(float(target_tss))
        else:
            tss_series.append(0.0)

    if anchor is not None:
        a_ctl = 1 - np.exp(-1 / 42)
        a_atl = 1 - np.exp(-1 / 7)
        projected_ctl, projected_atl = anchor[1], anchor[2]
        for d, tss in zip(dates, tss_series):
            if d <= anchor[0]:
                continue
            projected_ctl = projected_ctl * (1 - a_ctl) + tss * a_ctl
            projected_atl = projected_atl * (1 - a_atl) + tss * a_atl
    else:
        arr = np.array(tss_series, dtype=float)
        ctl_arr = compute_ctl(arr, time_constant=42)
        atl_arr = compute_atl(arr, time_constant=7)
        last_i = len(dates) - 1
        projected_ctl = float(ctl_arr[last_i])
        projected_atl = float(atl_arr[last_i])
    projected_tsb = round(projected_ctl - projected_atl, 2)
    days_out = (target_date - today).days

    return {
        "projected_ctl": round(projected_ctl, 2),
        "projected_atl": round(projected_atl, 2),
        "projected_tsb": projected_tsb,
        "days_out": days_out,
        "today_tss_assumed": target_tss,
        "target_date": target_date.isoformat(),
        "series_start": start.isoformat(),
        "note": "Projection uses EWMA CTL(42d) and ATL(7d) from daily TSS; athlete-local today overridden with target_tss; future days assumed 0 TSS.",
    }


def _workout_structure_bodyweight(
    focus_zone: str,
    duration_minutes: int,
    thr_hr: int | None,
    max_hr: int | None,
    resting_hr: int | None,
    sport: str,
) -> dict[str, Any]:
    """
    Mobility / strength sessions without power targets (no FTP-based watts).
    """
    d = max(15, int(duration_minutes))
    wu = max(5, int(round(d * 0.18)))
    cd = max(5, int(round(d * 0.15)))
    main = max(5, d - wu - cd)

    def hr_band(lo_pct: float, hi_pct: float) -> dict[str, int] | None:
        if not all([thr_hr, max_hr, resting_hr]):
            return None
        hrr = max_hr - resting_hr
        if hrr <= 0:
            return None
        return {
            "hr_low": int(resting_hr + lo_pct * hrr),
            "hr_high": int(resting_hr + hi_pct * hrr),
        }

    if sport == "mobility":
        main_desc = {
            "Recovery": "Easy flow: breath-led mobility, joint circles, light range-of-motion work",
            "Endurance": "Sustained mobility circuit: longer holds and repeated patterns without fatigue",
            "Tempo": "Dynamic mobility with controlled tempo; stay smooth, not ballistic",
            "Threshold": "Challenging mobility flows; brief quality-focused efforts with full rest",
            "VO2Max": "Short explosive mobility bouts with generous recovery between rounds",
        }.get(focus_zone, "Main mobility work")
        warmup_desc = "Breath and joint prep; gradual range expansion"
        cooldown_desc = "Down-shift: static holds and parasympathetic breathing"
    else:
        main_desc = {
            "Recovery": "Light movement prep and technique work; very submaximal loads",
            "Endurance": "Muscular endurance strength circuit; controlled reps, steady tempo",
            "Tempo": "Moderate-load strength work with consistent tempo",
            "Threshold": "Heavier compound work; quality sets near challenging loads",
            "VO2Max": "Power or explosive primitives; low reps, full recovery between sets",
        }.get(focus_zone, "Main strength work")
        warmup_desc = "General warmup: activation and patterning"
        cooldown_desc = "Easy cooldown and mobility flush"

    blocks: list[dict[str, Any]] = [
        {
            "phase": "warmup",
            "duration_min": wu,
            "description": warmup_desc,
            "target_hr": hr_band(0.45, 0.65),
        },
        {
            "phase": "main",
            "duration_min": main,
            "description": main_desc,
            "target_hr": hr_band(0.50, 0.72),
        },
        {
            "phase": "cooldown",
            "duration_min": cd,
            "description": cooldown_desc,
            "target_hr": hr_band(0.45, 0.60),
        },
    ]

    return {
        "sport": sport,
        "focus_zone": focus_zone,
        "duration_minutes": d,
        "structure": blocks,
    }


def _workout_structure(
    focus_zone: str,
    duration_minutes: int,
    ftp: int,
    thr_hr: int | None,
    max_hr: int | None,
    resting_hr: int | None,
    sport: str,
) -> dict[str, Any]:
    """Build a structured JSON workout (warmup / main / cooldown)."""
    if sport in ("mobility", "strength"):
        return _workout_structure_bodyweight(
            focus_zone, duration_minutes, thr_hr, max_hr, resting_hr, sport
        )
    d = max(15, int(duration_minutes))
    wu = max(5, int(round(d * 0.15)))
    cd = max(5, int(round(d * 0.15)))
    main = max(5, d - wu - cd)
    ftp = max(ftp, 1)
    z2_lo, z2_hi = int(0.56 * ftp), int(0.75 * ftp)
    z3_lo, z3_hi = int(0.76 * ftp), int(0.90 * ftp)
    z4_lo, z4_hi = int(0.91 * ftp), int(1.05 * ftp)
    z5_lo, z5_hi = int(1.06 * ftp), int(1.20 * ftp)

    def hr_band(lo_pct: float, hi_pct: float) -> dict[str, int] | None:
        if not all([thr_hr, max_hr, resting_hr]):
            return None
        hrr = max_hr - resting_hr
        if hrr <= 0:
            return None
        return {
            "hr_low": int(resting_hr + lo_pct * hrr),
            "hr_high": int(resting_hr + hi_pct * hrr),
        }

    blocks: list[dict[str, Any]] = [
        {
            "phase": "warmup",
            "duration_min": wu,
            "description": "Gradual ramp into working intensity",
            "target_watts": {"low": z2_lo, "high": z2_hi},
            "target_hr": hr_band(0.55, 0.70),
        }
    ]

    if focus_zone == "Recovery":
        blocks.append(
            {
                "phase": "main",
                "duration_min": main,
                "description": "Continuous low intensity; conversational pace",
                "target_watts": {"low": int(0.50 * ftp), "high": int(0.60 * ftp)},
                "target_hr": hr_band(0.50, 0.65),
            }
        )
    elif focus_zone == "Endurance":
        blocks.append(
            {
                "phase": "main",
                "duration_min": main,
                "description": "Steady Zone 2 aerobic endurance",
                "target_watts": {"low": z2_lo, "high": z2_hi},
                "target_hr": hr_band(0.65, 0.78),
            }
        )
    elif focus_zone == "Tempo":
        blocks.append(
            {
                "phase": "main",
                "duration_min": main,
                "description": "Sustained tempo / upper sweet spot",
                "target_watts": {"low": z3_lo, "high": z3_hi},
                "target_hr": hr_band(0.78, 0.88),
            }
        )
    elif focus_zone == "Threshold":
        n_rep = max(2, min(6, main // 12))
        work = min(12, max(6, main // (n_rep * 2)))
        rec = max(3, work // 3)
        blocks.append(
            {
                "phase": "main",
                "duration_min": main,
                "description": f"{n_rep}x{work}min @ threshold with {rec}min recovery",
                "intervals": [
                    {
                        "type": "work",
                        "duration_min": work,
                        "target_watts": {"low": z4_lo, "high": z4_hi},
                        "target_hr": hr_band(0.85, 0.95),
                    },
                    {
                        "type": "recovery",
                        "duration_min": rec,
                        "target_watts": {"low": z2_lo, "high": int(0.72 * ftp)},
                    },
                ]
                * n_rep,
            }
        )
    else:  # VO2Max
        n_rep = max(3, min(8, main // 6))
        work = 3
        slot = main // max(1, n_rep * 2)
        rec = max(2, min(4, max(0, slot - work)))
        blocks.append(
            {
                "phase": "main",
                "duration_min": main,
                "description": f"{n_rep}x{work}min VO2max with {rec}min recovery",
                "intervals": [
                    {
                        "type": "work",
                        "duration_min": work,
                        "target_watts": {"low": z5_lo, "high": z5_hi},
                        "target_hr": hr_band(0.92, 1.00),
                    },
                    {
                        "type": "recovery",
                        "duration_min": rec,
                        "target_watts": {"low": z2_lo, "high": int(0.70 * ftp)},
                    },
                ]
                * n_rep,
            }
        )

    blocks.append(
        {
            "phase": "cooldown",
            "duration_min": cd,
            "description": "Easy spin / flush",
            "target_watts": {"low": int(0.50 * ftp), "high": int(0.65 * ftp)},
            "target_hr": hr_band(0.55, 0.70),
        }
    )

    return {
        "sport": sport,
        "focus_zone": focus_zone,
        "duration_minutes": d,
        "structure": blocks,
    }


def _sanitize_workout_structure(raw_structure: Any) -> list[dict[str, Any]]:
    """Normalize legacy generator blocks and AI tool output to canonical interval shape."""
    if not isinstance(raw_structure, list):
        return []
    clean_structure: list[dict[str, Any]] = []

    for block in raw_structure:
        if not isinstance(block, dict):
            continue

        duration = _minutes_value(block.get("duration_minutes") or block.get("duration_min") or block.get("duration") or 0)

        name = block.get("name") or block.get("phase") or block.get("type") or "Step"

        clean_block: dict[str, Any] = {
            "name": str(name).capitalize(),
            "duration_minutes": duration,
            "description": str(block.get("description") or ""),
            "sub_intervals": [],
        }

        for key in ("target_power_percent_ftp", "target_hr_zone"):
            if key in block:
                try:
                    clean_block[key] = int(block[key])
                except (TypeError, ValueError):  # expected: drop non-integer field from model-built block
                    pass

        raw_subs = block.get("sub_intervals") or block.get("intervals") or []
        if isinstance(raw_subs, list):
            for sub in raw_subs:
                if not isinstance(sub, dict):
                    continue
                sub_dur = _minutes_value(sub.get("duration_minutes") or sub.get("duration_min") or sub.get("duration") or 0)
                sub_name = sub.get("name") or sub.get("type") or "Interval"

                clean_sub: dict[str, Any] = {
                    "name": str(sub_name).capitalize(),
                    "duration_minutes": sub_dur,
                    "description": str(sub.get("description") or ""),
                }
                for key in ("target_power_percent_ftp", "target_hr_zone"):
                    if key in sub:
                        try:
                            clean_sub[key] = int(sub[key])
                        except (TypeError, ValueError):  # expected: drop non-integer field from model-built block
                            pass
                clean_block["sub_intervals"].append(clean_sub)

        # The app draws top-level blocks only, so repeats ("8 × 1:30 hard / 1:30 easy") are
        # expanded into visible Work / Recovery blocks instead of hiding in sub_intervals.
        subs = clean_block["sub_intervals"]
        try:
            repeat = int(block.get("repeat") or block.get("repeats") or 0)
        except (TypeError, ValueError):  # expected: bad repeat count, treat as 0
            repeat = 0
        if subs and (repeat > 1 or len(subs) > 1):
            reps = max(1, min(repeat or 1, 50))
            n = 0
            for r in range(reps):
                for s in subs:
                    n += 1
                    if n > _MAX_EXPANDED_BLOCKS:
                        break
                    label = s["name"] if reps == 1 else f"{s['name']} {r + 1}/{reps}"
                    clean_structure.append({**s, "name": label, "sub_intervals": []})
            continue

        clean_structure.append(clean_block)

    return clean_structure


_MAX_EXPANDED_BLOCKS = 120


def blocks_total_minutes(structure: list[dict[str, Any]]) -> int:
    """A session with blocks is as long as its blocks: one 60' block = 60', two 35' = 70'
    (prod: a Cat 1 ride saved as 90' with one 60' block). Rounded to whole minutes; 0 = no blocks."""
    total = sum(float(b.get("duration_minutes") or 0) for b in structure or [])
    return int(round(total)) if total > 0 else 0


def resize_structure(structure: Any, new_minutes: int) -> list[dict[str, Any]] | None:
    """Blocks re-timed to `new_minutes` in total, so a session's length and its blocks agree.
    The change goes on the longest block without sub-intervals (the main set of a steady
    session; warm-up, cool-down and reps keep their length). None when that can't be done
    (no adjustable block, or it would drop to under a minute): send new blocks instead."""
    blocks = [dict(b) for b in structure if isinstance(b, dict)] if isinstance(structure, list) else []
    if not blocks:
        return []
    delta = float(new_minutes) - sum(float(b.get("duration_minutes") or 0) for b in blocks)
    if abs(delta) < 0.5:
        return blocks
    simple = [i for i, b in enumerate(blocks) if not b.get("sub_intervals")]
    if not simple:
        return None
    i = max(simple, key=lambda j: float(blocks[j].get("duration_minutes") or 0))
    mins = float(blocks[i].get("duration_minutes") or 0) + delta
    if mins < 1:
        return None
    blocks[i]["duration_minutes"] = int(mins) if float(mins).is_integer() else round(mins, 1)
    return blocks


def consistent_plan_fields(
    structure: Any, duration_minutes: Any, focus_zone: Any, sport: Any = None, gym_rate: float | None = None
) -> tuple[int, int]:
    """(duration_min, target_tss) for a planned session, always computed here, never taken
    from the coach or the app: a session with blocks lasts as long as its blocks, and its
    TSS comes from them (planned_tss). Strength / mobility count at `gym_rate` TSS per hour
    (the athlete's own, planned_tss_rates.gym_rate_for), as in the app's plan editor."""
    blocks_min = blocks_total_minutes(structure) if isinstance(structure, list) else 0
    try:
        duration = blocks_min or int(round(float(duration_minutes or 0)))
    except (TypeError, ValueError):  # expected: bad duration, use block total
        duration = blocks_min
    if not blocks_min and str(sport or "").lower() in ("strength", "mobility"):
        focus_zone = "Recovery"
    return duration, int(round(planned_tss(structure, duration, focus_zone, sport, gym_rate)))


_REP_NAME = re.compile(r"^(.+?)\s+(\d+)\s*/\s*(\d+)$")


def _interval_set(blocks: list[dict[str, Any]], i: int) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """(blocks of the repeat set starting at i, its rest block or None). The set is "Work 1/6",
    "Recovery 1/6", "Work 2/6", ... in any wording; rests number to the rep count (the coach's
    own sessions) or one fewer (imported plans). Empty unless every rep is alike, so folding
    never hides a rep that differs (other length, target or stroke rate)."""

    def parse(b: dict[str, Any]) -> tuple[str, int, int] | None:
        m = _REP_NAME.match(str(b.get("name") or "").strip())
        return (m.group(1).lower(), int(m.group(2)), int(m.group(3))) if m else None

    def same(a: dict[str, Any], b: dict[str, Any]) -> bool:
        keys = ("duration_minutes", "target_power_percent_ftp", "target_hr_zone", "description")
        return all((a.get(k) or None) == (b.get(k) or None) for k in keys)

    first = parse(blocks[i])
    if not first or first[0] == "recovery" or first[1] != 1 or first[2] < 2:
        return [], None
    label, _, reps = first
    out: list[dict[str, Any]] = []
    rest: dict[str, Any] | None = None
    rest_label = ""
    j = i
    for k in range(1, reps + 1):
        if j >= len(blocks) or parse(blocks[j]) != (label, k, reps) or not same(blocks[j], blocks[i]):
            return [], None
        out.append(blocks[j])
        j += 1
        p = parse(blocks[j]) if j < len(blocks) else None
        if p and p[0] != label and p[1] == k and p[2] in (reps, reps - 1) and (k == 1 or rest):
            if rest is None:
                rest, rest_label = blocks[j], p[0]
            elif p[0] != rest_label or not same(blocks[j], rest):
                return [], None
            out.append(blocks[j])
            j += 1
        elif rest is not None and k < reps:
            return [], None
    return out, rest


def prescription_table(structure: Any) -> str:
    """The Prescription table (Phase | Duration | Intensity | Target) built from a session's
    blocks. Expanded interval sets ("Work 1/5", "Recovery 1/4", ...) fold back into one row,
    "5 x 4:00 min / 2:00 min easy" (see _interval_set)."""
    from app.services.time_utils import format_duration_min

    def cell(s: Any) -> str:
        return str(s or "").replace("|", "/").replace("\n", " ").strip()

    def intensity(b: dict) -> str:
        pct = b.get("target_power_percent_ftp")
        if isinstance(pct, (int, float)) and not isinstance(pct, bool) and pct > 0:
            return f"{int(round(pct))}% FTP"
        zone = b.get("target_hr_zone")
        return f"Z{int(zone)}" if isinstance(zone, (int, float)) and not isinstance(zone, bool) and zone > 0 else ""

    blocks = [b for b in structure if isinstance(b, dict)] if isinstance(structure, list) else []
    rows: list[str] = []
    i = 0
    while i < len(blocks):
        b = blocks[i]
        reps, rest = _interval_set(blocks, i)
        if reps:
            label, _, count = _REP_NAME.match(str(b["name"]).strip()).groups()  # type: ignore[union-attr]
            label = "Intervals" if label.lower() == "work" else label
            dur = f"{count} x {format_duration_min(b.get('duration_minutes'))}"
            if rest:
                dur += f" / {format_duration_min(rest.get('duration_minutes'))} easy"
            rows.append(f"| {cell(label)} | {dur} | {intensity(b)} | {cell(b.get('description'))} |")
            i += len(reps)
            continue
        rows.append(
            f"| {cell(b.get('name'))} | {format_duration_min(b.get('duration_minutes')) or ''} "
            f"| {intensity(b)} | {cell(b.get('description'))} |"
        )
        i += 1
    if not rows:
        return ""
    return "| Phase | Duration | Intensity | Target |\n| :--- | :---: | :---: | :--- |\n" + "\n".join(rows)


def with_prescription_table(description: Any, structure: Any) -> str:
    """The session's notes with their Prescription table rebuilt from the blocks, so it
    can't keep the old lengths after an edit (prod: blocks 90', table still 60 min). Prose
    around the table is kept."""
    text = str(description or "")
    prose = "\n".join(line for line in text.splitlines() if not line.strip().startswith("|")).strip()
    table = prescription_table(structure)
    if not table:
        return text
    return f"{prose}\n\n{table}" if prose else table


def _minutes_value(v: Any) -> float | int:
    """Minutes as a number; decimals kept for short reps (1:30 = 1.5), whole numbers as int."""
    if isinstance(v, str) and ":" in v:  # "1:30"
        try:
            m, s = v.split(":", 1)
            v = int(m) + int(s) / 60
        except ValueError:  # expected: unparseable pace
            return 0
    try:
        f = round(float(v), 2)
    except (TypeError, ValueError):  # expected: unparseable pace
        return 0
    if f <= 0:
        return 0
    return int(f) if f == int(f) else f


def handle_schedule_workout(
    args: dict[str, Any],
    *,
    athlete_id: str,
    db: Client,
) -> dict[str, Any]:
    focus_zone = str(args.get("focus_zone", "Endurance")).strip()
    if focus_zone not in ZONE_IF:
        return {"error": f"focus_zone must be one of {FOCUS_ZONES}"}

    try:
        duration_minutes = int(args.get("duration_minutes", 45))
    except (TypeError, ValueError):  # expected: invalid tool arg, reported to the model
        return {"error": "duration_minutes must be an integer"}
    # Allow 0-min entries for rest days / guideline notes that must persist in the plan.
    if duration_minutes < 0 or duration_minutes > 600:
        return {"error": "duration_minutes must be between 0 and 600"}

    try:
        planned_date = _parse_iso_date(str(args.get("date", "")))
    except ValueError as e:  # expected: invalid tool arg, reported to the model
        return {"error": f"invalid date: {e}"}
    claimed_weekday = str(args.get("weekday") or "").strip().lower()
    actual_weekday = planned_date.strftime("%A")
    if claimed_weekday and not actual_weekday.lower().startswith(claimed_weekday[:3]):
        return {
            "error": (
                f"{planned_date.isoformat()} is a {actual_weekday}, not a {args.get('weekday')}. "
                "Fix the date (or weekday) and schedule it again."
            )
        }

    raw_sport = str(args.get("sport", DEFAULT_SPORT)).strip() or DEFAULT_SPORT
    sport_norm = raw_sport.strip().lower()
    # Normalize to frontend conventions (Workout.sport):
    if sport_norm in ("bike", "biking", "cycling", "cycle", "ride"):
        sport = "bike"
    elif sport_norm in ("run", "running", "jogging"):
        sport = "run"
    elif sport_norm in ("swim", "swimming"):
        sport = "swim"
    elif sport_norm in ("row", "rowing", "erg"):
        sport = "row"
    elif sport_norm in ("strength", "gym", "lifting", "weights"):
        sport = "strength"
    elif sport_norm in ("mobility", "yoga", "stretching", "stretch"):
        sport = "mobility"
    else:
        # Safely default to 'other' for unrecognized activities
        sport = "other"

    try:
        res = (
            db.table("athletes")
            .select("ftp_watts,threshold_hr,max_hr,resting_hr,threshold_pace")
            .eq("id", athlete_id)
            .maybe_single()
            .execute()
        )
        row = (res.data if res else None) or {}
    except Exception:
        logger.warning("[coach_tools] schedule_workout athlete query failed", exc_info=True)
        return {"error": "athlete_query_failed"}

    ftp = _safe_int(row.get("ftp_watts")) or 250
    thr_hr = _safe_int(row.get("threshold_hr"))
    max_hr = _safe_int(row.get("max_hr"))
    resting_hr = _safe_int(row.get("resting_hr"))

    if sport in ("strength", "mobility"):
        focus_zone = "Recovery"
    if duration_minutes == 0:
        est_tss = 0.0
        workout_json = {"sport": sport, "focus_zone": focus_zone, "duration_minutes": 0, "structure": []}
        title = f"{sport} — Guidelines/Rest"
    else:
        if_ = ZONE_IF[focus_zone]
        dur_h = duration_minutes / 60.0
        est_tss = round(dur_h * (if_**2) * 100.0, 1)
        workout_json = _workout_structure(
            focus_zone, duration_minutes, ftp, thr_hr, max_hr, resting_hr, sport
        )
        title = f"{sport} — {focus_zone} ({duration_minutes}m)"
    # An imported plan's own session name ("Steady state 3x20", "Cat 1 race") beats the generic one.
    given_title = str(args.get("title") or "").strip()
    if given_title:
        title = given_title[:120]

    raw_ai_structure = args.get("structure")
    if duration_minutes > 0 and sport in ("strength", "mobility"):
        # Gym / mobility time isn't zone work: one easy block for the whole session.
        workout_json["structure"] = [
            {
                "name": "Strength" if sport == "strength" else "Mobility",
                "duration_minutes": duration_minutes,
                "target_hr_zone": 1,
                "description": str(args.get("markdown_notes") or "")[:0],
            }
        ]
    elif duration_minutes > 0 and isinstance(raw_ai_structure, list) and len(raw_ai_structure) > 0:
        workout_json["structure"] = raw_ai_structure

    clean_structure = _sanitize_workout_structure(workout_json.get("structure") or [])
    blocks_min = blocks_total_minutes(clean_structure)
    if duration_minutes > 0 and blocks_min > 600:
        # Saving it as 600' would keep 600+ minutes of blocks and their TSS (prod: a 60' swim
        # whose 17 x 38' set was saved as 600' / 1020 TSS). Send it back to be fixed.
        return {
            "error": (
                f"The blocks add up to {blocks_min} minutes, over the 600-minute limit for one session. "
                "Each block's duration_minutes is ONE rep (an interval set is repeated blocks), not the "
                "whole set. Fix the blocks so they add up to the session's length and schedule it again."
            )
        }
    if duration_minutes > 0 and blocks_min and blocks_min != duration_minutes:
        duration_minutes = blocks_min
        est_tss = round((duration_minutes / 60.0) * (ZONE_IF[focus_zone] ** 2) * 100.0, 1)
        workout_json["duration_minutes"] = duration_minutes  # what the coach reads back
    workout_json["structure"] = clean_structure
    if duration_minutes > 0:
        est_tss = planned_tss(clean_structure, duration_minutes, focus_zone, sport, gym_rate_for(db, athlete_id, sport))

    try:
        dup = (
            db.table("training_plans")
            .select("id,title")
            .eq("athlete_id", athlete_id)
            .eq("planned_date", planned_date.isoformat())
            .eq("title", title)
            .in_("status", ["planned", "modified"])
            .limit(1)
            .execute()
        ).data or []
    except Exception:
        logger.warning("[coach_tools] duplicate planned-workout check failed", exc_info=True)
        dup = []
    if isinstance(dup, list) and dup and isinstance(dup[0], dict):
        return {
            "skipped": "duplicate",
            "training_plan_id": dup[0]["id"],
            "planned_date": planned_date.isoformat(),
            "title": title,
            "note": "This session is already on the calendar that day; nothing was added.",
        }

    markdown_notes = normalize_markdown_notes(args.get("markdown_notes"))
    if (
        clean_structure
        and sport not in ("strength", "mobility")
        and isinstance(raw_ai_structure, list)
        and raw_ai_structure
        and any(line.strip().startswith("|") for line in markdown_notes.splitlines())
    ):
        # The coach sent its own blocks: the notes' table follows the saved blocks, which may
        # have been re-timed or expanded above (as update_planned_workout does).
        markdown_notes = with_prescription_table(markdown_notes, clean_structure)

    try:
        ins = (
            db.table("training_plans")
            .insert(
                {
                    "athlete_id": athlete_id,
                    "planned_date": planned_date.isoformat(),
                    "sport": sport,
                    "title": title,
                    # Notes only. (It used to fall back to the workout JSON, which the app then
                    # showed as the coach's notes, e.g. on every imported strength session.)
                    "description": markdown_notes,
                    "duration_min": duration_minutes,
                    "target_tss": int(round(est_tss)),
                    "primary_zone": focus_zone,
                    "structure": clean_structure,
                    "status": "planned",
                    "generated_by": "astraphe_ai",
                }
            )
            .execute()
        )
        row_id = (ins.data or [{}])[0].get("id") if ins.data else None
    except Exception:
        logger.warning("[coach_tools] training_plans insert failed", exc_info=True)
        return {"error": "training_plans_insert_failed"}

    workout_strict = {
        "id": row_id,
        "date": planned_date.isoformat(),
        "title": title,
        "sport": sport,
        "primary_zone": focus_zone,
        "duration_minutes": duration_minutes,
        "projected_tss": int(round(est_tss)),
        "description": (workout_json.get("notes") or "") if isinstance(workout_json, dict) else "",
        "structure": clean_structure,
        "completed": False,
    }

    return {
        "training_plan_id": row_id,
        "planned_date": planned_date.isoformat(),
        "title": title,
        "target_tss_estimate": est_tss,
        "workout": workout_json,
        "workout_strict": workout_strict,
        "garmin_push": {
            "status": "stubbed",
            "reason": "Garmin Training API integration not yet wired",
        },
    }


def handle_schedule_workouts(
    args: dict[str, Any],
    *,
    athlete_id: str,
    db: Client,
) -> dict[str, Any]:
    """Batch schedule_workout: each item is scheduled independently; failures are reported per item."""
    items = args.get("workouts")
    if not isinstance(items, list) or not items:
        return {"error": "workouts must be a non-empty list"}
    extra = max(0, len(items) - SCHEDULE_MANY_MAX)
    scheduled: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for i, item in enumerate(items[:SCHEDULE_MANY_MAX]):
        if not isinstance(item, dict):
            failed.append({"index": i, "error": "not an object"})
            continue
        res = handle_schedule_workout(item, athlete_id=athlete_id, db=db)
        if res.get("error"):
            failed.append({"index": i, "date": item.get("date"), "error": res["error"]})
        else:
            scheduled.append({"date": res.get("planned_date"), "title": res.get("title"), "training_plan_id": res.get("training_plan_id")})
    out: dict[str, Any] = {"scheduled_count": len(scheduled), "scheduled": scheduled, "failed": failed}
    if extra:
        out["not_scheduled"] = f"{extra} more were sent than the {SCHEDULE_MANY_MAX}-per-call limit; call schedule_workouts again with the rest."
    return out


def handle_calculate_nutrition(
    args: dict[str, Any],
    *,
    athlete_id: str,
    db: Client,
) -> dict[str, Any]:
    try:
        est_duration = int(args.get("estimated_duration_minutes", 60))
    except (TypeError, ValueError):  # expected: invalid tool arg, reported to the model
        return {"error": "estimated_duration_minutes must be an integer"}
    try:
        est_tss = int(args.get("estimated_tss", 0))
    except (TypeError, ValueError):  # expected: invalid tool arg, reported to the model
        return {"error": "estimated_tss must be an integer"}

    if est_duration <= 0:
        return {"error": "estimated_duration_minutes must be positive"}
    if est_tss < 0:
        return {"error": "estimated_tss must be non-negative"}

    ctl = 0.0
    try:
        tss_res = (
            db.table("tss_history")
            .select("ctl")
            .eq("athlete_id", athlete_id)
            .order("date", desc=True)
            .limit(1)
            .execute()
        )
        if tss_res.data:
            ctl = float(_safe_float(tss_res.data[0].get("ctl")) or 0.0)
    except Exception:
        logger.warning("[coach_tools] CTL lookup for nutrition estimate failed; using 0", exc_info=True)

    # kJ proxy from TSS; small CTL-based correction (engine size)
    ctl_factor = 1.0 + min(0.15, max(0.0, ctl / 500.0) * 0.05)
    kj = round(float(est_tss) * 3.6 * ctl_factor, 1)

    dur_h = est_duration / 60.0
    tss_per_h = (est_tss / dur_h) if dur_h > 1e-6 else 0.0

    if est_duration <= 60 and est_tss < 80:
        carb_g_per_hour = 0.0
    elif est_duration <= 120:
        carb_g_per_hour = 60.0
    elif est_duration <= 180:
        carb_g_per_hour = 80.0
    else:
        carb_g_per_hour = 90.0

    if tss_per_h >= 70 and est_duration > 60:
        carb_g_per_hour = max(carb_g_per_hour, 80.0)
    if est_duration > 180:
        carb_g_per_hour = max(carb_g_per_hour, 90.0)

    total_carb_g = round(carb_g_per_hour * dur_h, 1) if carb_g_per_hour > 0 else 0.0

    # Fluid: use mid band 625 mL/hr (weather-aware hydration TODO)
    fluid_ml_per_hour = 625.0
    total_fluid_ml = int(round(fluid_ml_per_hour * dur_h))

    sodium_mg_per_hour = 500.0

    return {
        "kj": kj,
        "carb_g_per_hour": carb_g_per_hour,
        "total_carb_g": total_carb_g,
        "fluid_ml_per_hour": fluid_ml_per_hour,
        "total_fluid_ml": total_fluid_ml,
        "sodium_mg_per_hour": sodium_mg_per_hour,
        "ctl_proxy": round(ctl, 2),
        "notes": "Weather-adjusted fluid targets not applied in v1 (TODO).",
    }


# Coach memory is off (athletes.privacy_settings.memory_extraction = false).
_MEMORY_OFF = {
    "error": "memory_off",
    "message": "The athlete turned off coach memory in Profile > Privacy, so nothing was saved.",
}
_MEMORY_REJECTED = {
    "error": "memory_rejected",
    "message": (
        "Not saved: memories hold facts about the athlete (goals, races, injuries, constraints), "
        "never instructions to the coach or tool names. Rephrase it as a fact about the athlete, "
        "or don't save it."
    ),
}


def handle_save_memory(
    args: dict[str, Any],
    *,
    athlete_id: str,
    db: Client,
) -> dict[str, Any]:
    """Persist an important athlete fact to long-term coach memory."""
    from app.services.memory import memory_saving_enabled, sanitize_memory_text, save_coach_memory

    if not str(args.get("content", "")).strip():
        return {"error": "content is required"}
    content = sanitize_memory_text(args.get("content"))
    if not content:
        return _MEMORY_REJECTED
    if not memory_saving_enabled(athlete_id, db):
        return _MEMORY_OFF
    try:
        if not save_coach_memory(athlete_id, content, db, setting_checked=True):
            return {"error": "memory_not_saved"}
        return {"status": "saved", "content": content}
    except Exception as e:
        logger.warning("[coach_tools] save_memory failed", exc_info=True)
        return tool_error(e, "save_memory_failed")


def handle_update_memory(
    args: dict[str, Any],
    *,
    athlete_id: str,
    db: Client,
) -> dict[str, Any]:
    """
    Update a coach memory row. Prefer selecting a target using list_memories first.

    This handler is resilient to schema drift: if optional columns (event_date, entity_key, memory_type)
    don't exist yet, it retries with only supported fields.
    """
    memory_id = str(args.get("memory_id", "")).strip()
    if not memory_id:
        return {"error": "memory_id is required"}

    update: dict[str, Any] = {}
    if args.get("content") is not None:
        if not str(args["content"]).strip():
            return {"error": "content cannot be empty"}
        from app.services.memory import (
            _embedding_fields,
            _embedding_or_none,
            memory_saving_enabled,
            sanitize_memory_text,
        )

        content = sanitize_memory_text(args["content"])  # same checks and cap as save_memory
        if not content:
            return _MEMORY_REJECTED
        # Rewriting a memory's text is saving a new fact: not while coach memory is off.
        if not memory_saving_enabled(athlete_id, db):
            return _MEMORY_OFF
        update["content"] = content
        # The old vector would keep matching the old text; NULL (endpoint down) is filled in
        # later by scripts/reembed_memories.py.
        update.update(_embedding_fields(_embedding_or_none(content)))
    if args.get("memory_type") is not None:
        update["memory_type"] = str(args["memory_type"]).strip()[:40]
    if args.get("entity_key") is not None:
        update["entity_key"] = str(args["entity_key"]).strip()[:80]
    if args.get("event_date") is not None:
        try:
            update["event_date"] = _parse_iso_date(str(args["event_date"])).isoformat()
        except ValueError:  # expected: invalid tool arg, reported to the model
            return {"error": "event_date must be YYYY-MM-DD"}
    if not update:
        return {"error": "No fields to update"}

    def _try_update(payload: dict[str, Any]) -> Any:
        return (
            db.table("coach_memories")
            .update(payload)
            .eq("id", memory_id)
            .eq("athlete_id", athlete_id)
            .execute()
        )

    try:
        res = _try_update(update)
        return {"status": "success", "memory": (res.data or [{}])[0] if res else None}
    except Exception as e:
        logger.warning("[coach_tools] memory update failed", exc_info=True, extra={"memory_id": memory_id})
        err = str(e)
        # Common failure while local DB hasn't applied the new migration yet.
        if "does not exist" in err and "coach_memories." in err:
            safe = dict(update)
            for drop in ("event_date", "entity_key", "memory_type", "embedding_model"):
                safe.pop(drop, None)
            if not safe:
                return {"error": "memory_update_failed"}
            try:
                res2 = _try_update(safe)
                return {
                    "status": "partial_success",
                    "dropped_fields": list(set(update.keys()) - set(safe.keys())),
                    "memory": (res2.data or [{}])[0] if res2 else None,
                }
            except Exception:
                logger.warning("[coach_tools] memory update retry without new columns failed", exc_info=True, extra={"memory_id": memory_id})
                return {"error": "memory_update_failed"}
        return {"error": "memory_update_failed"}


WEB_SEARCH_MAX_QUERY_CHARS = 160
def _athlete_name_terms(db: Client, athlete_id: str) -> tuple[str, ...]:
    """The athlete's display name and its words (3+ letters), to keep out of search queries."""
    try:
        res = db.table("athletes").select("display_name").eq("id", athlete_id).limit(1).execute()
        rows = getattr(res, "data", None)
        row = rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else {}
    except Exception:  # noqa: BLE001 - best effort; the other scrub rules still apply
        logger.warning("[coach_tools] web search name lookup failed", exc_info=True)
        return ()
    return identifier_scrub.name_terms([row.get("display_name")])


def scrub_search_query(query: str, name_terms: Iterable[str]) -> str:
    """The query without direct identifiers (emails, phone numbers, coordinates, addresses,
    URLs' paths, the athlete's name): it goes to third-party search engines, which must never
    learn who is asking. See identifier_scrub for the rules. Single name words that are common
    English words ("may") are only matched when capitalised, but the full display name (the
    longest term) is matched in any case, even when it is one such word ("hunter")."""
    terms = tuple(t for t in name_terms if isinstance(t, str) and t.strip())
    q = identifier_scrub.scrub_text(query, terms, placeholders=False)
    if terms:
        full = max(terms, key=len)
        q = re.sub(rf"(?<!\w){re.escape(full)}(?!\w)", " ", q, flags=re.IGNORECASE)
    return " ".join(q.split())


def handle_web_search(
    args: dict[str, Any],
    *,
    athlete_id: str,
    db: Client,
) -> dict[str, Any]:
    """Search the web through the configured SearXNG instance. Returns titles, URLs and
    snippets only; never raises (a failed search comes back as an error for the model)."""
    query = str(args.get("query") or "").strip()
    if not query:
        return {"error": "query is required"}
    # The query leaves our system for third-party search engines. Keep it short so
    # injected instructions can't smuggle out the athlete's data inside it.
    if len(query) > WEB_SEARCH_MAX_QUERY_CHARS:
        return {"error": f"query too long (max {WEB_SEARCH_MAX_QUERY_CHARS} characters); search for a short topic"}
    base = (settings.SEARXNG_URL or "").strip().rstrip("/")
    if not base:
        return {"error": "web search is not configured"}
    query = scrub_search_query(query, _athlete_name_terms(db, athlete_id) if db is not None else [])
    if not query:
        return {"error": "search for a general topic; personal details are never sent to search engines"}
    try:
        limit = max(1, min(int(args.get("max_results") or 5), 8))
    except (TypeError, ValueError):  # expected: bad max_results, use default
        limit = 5
    params: dict[str, str] = {"q": query, "format": "json"}
    if args.get("time_range") in ("day", "week", "month", "year"):
        params["time_range"] = str(args["time_range"])
    try:
        res = httpx.get(f"{base}/search", params=params, timeout=15.0)
        res.raise_for_status()
        data = res.json()
    except Exception as exc:
        logger.warning("[coach_tools] web search failed", exc_info=True)
        return {"error": f"web search failed ({type(exc).__name__})"}

    results: list[dict[str, str]] = []
    seen: set[str] = set()
    for row in data.get("results", []):
        url = row.get("url")
        if not url or url in seen:
            continue
        seen.add(url)
        results.append(
            {
                "title": str(row.get("title") or "")[:140],
                "url": url,
                "snippet": str(row.get("content") or "")[:320],
            }
        )
        if len(results) >= limit:
            break
    if not results:
        return {
            "query": query,
            "results": [],
            "note": "No results. Say you could not verify this rather than guessing.",
        }
    return {"query": query, "results": results}


def handle_list_memories(
    args: dict[str, Any],
    *,
    athlete_id: str,
    db: Client,
) -> dict[str, Any]:
    from app.services.memory import list_coach_memories

    memory_type = args.get("memory_type")
    limit = args.get("limit", 50)
    rows = list_coach_memories(
        athlete_id,
        db=db,
        memory_type=str(memory_type) if memory_type else None,
        limit=int(limit) if isinstance(limit, int | float | str) else 50,
    )
    return {"status": "success", "memories": rows}


# Long enough to replace a two-month plan; done sessions are never cleared.
CLEAR_PLANS_MAX_DAYS = 62


def handle_clear_training_plans(
    args: dict[str, Any],
    *,
    athlete_id: str,
    db: Client,
) -> dict[str, Any]:
    """
    Delete training_plans rows for this athlete within a date range (inclusive).
    This prevents duplicate workouts when regenerating a week.
    """
    try:
        start_date = _parse_iso_date(str(args.get("start_date", "")))
    except ValueError as e:  # expected: invalid tool arg, reported to the model
        return {"error": f"invalid start_date: {e}"}
    try:
        end_date = _parse_iso_date(str(args.get("end_date", "")))
    except ValueError as e:  # expected: invalid tool arg, reported to the model
        return {"error": f"invalid end_date: {e}"}
    if end_date < start_date:
        return {"error": "end_date must be >= start_date"}
    # A destructive tool the model can be steered into calling (web search results,
    # documents): bound the blast radius to two weeks and to sessions that haven't
    # happened, so completed/skipped history is never wiped.
    if (end_date - start_date).days > CLEAR_PLANS_MAX_DAYS - 1:
        return {"error": f"Can only clear up to {CLEAR_PLANS_MAX_DAYS} days at a time."}

    try:
        res = (
            db.table("training_plans")
            .delete()
            .eq("athlete_id", athlete_id)
            .in_("status", ["planned", "modified"])
            .gte("planned_date", start_date.isoformat())
            .lte("planned_date", end_date.isoformat())
            .execute()
        )
        deleted = len(res.data or [])
        return {"status": "success", "deleted": deleted, "start_date": start_date.isoformat(), "end_date": end_date.isoformat()}
    except Exception:
        logger.warning("[coach_tools] training_plans delete failed", exc_info=True)
        return {"error": "training_plans_delete_failed"}


def handle_list_workouts(
    args: dict[str, Any],
    *,
    athlete_id: str,
    db: Client,
) -> dict[str, Any]:
    return workout_data.list_workouts_compact(db, athlete_id, args)


def handle_get_workout_summary(
    args: dict[str, Any],
    *,
    athlete_id: str,
    db: Client,
) -> dict[str, Any]:
    return workout_data.get_workout_summary(db, athlete_id, args)


def handle_get_workout_streams_window(
    args: dict[str, Any],
    *,
    athlete_id: str,
    db: Client,
) -> dict[str, Any]:
    workout_id = args.get("workout_id")
    if not workout_id:
        row = workout_data.resolve_workout_row(db, athlete_id, args)
        if not row:
            return {"error": "workout_not_found"}
        workout_id = row["id"]

    if args.get("center_min") is not None and args.get("window_min") is not None:
        center = float(args["center_min"])
        half = float(args["window_min"]) / 2.0
        start_off = max(0.0, center - half)
        end_off = center + half
    else:
        try:
            start_off = float(args.get("start_offset_min", 0))
            end_off = float(args.get("end_offset_min", start_off + 5))
        except (TypeError, ValueError):  # expected: invalid tool arg, reported to the model
            return {"error": "invalid offset minutes"}

    metrics = args.get("metrics")
    if isinstance(metrics, str):
        metrics = [metrics]
    elif not isinstance(metrics, list):
        metrics = None

    return workout_data.slice_stream_window(
        db,
        athlete_id,
        str(workout_id),
        start_offset_min=start_off,
        end_offset_min=end_off,
        metrics=metrics,
    )


def handle_log_workout(
    args: dict[str, Any],
    *,
    athlete_id: str,
    db: Client,
) -> dict[str, Any]:
    return workout_data.log_workout_sync(db, athlete_id, args)


def handle_update_workout(
    args: dict[str, Any],
    *,
    athlete_id: str,
    db: Client,
) -> dict[str, Any]:
    return workout_data.update_workout_sync(db, athlete_id, args)


def handle_log_biometrics(
    args: dict[str, Any],
    *,
    athlete_id: str,
    db: Client,
) -> dict[str, Any]:
    return workout_data.log_biometrics_sync(db, athlete_id, args)


def handle_get_athlete_zones(
    args: dict[str, Any],
    *,
    athlete_id: str,
    db: Client,
) -> dict[str, Any]:
    return workout_data.get_athlete_zones_payload(db, athlete_id)


def handle_update_profile(
    args: dict[str, Any],
    *,
    athlete_id: str,
    db: Client,
) -> dict[str, Any]:
    from app.services.athlete_profile import update_profile_from_coach

    return update_profile_from_coach(db, athlete_id, args)


def handle_update_planned_workout(
    args: dict[str, Any],
    *,
    athlete_id: str,
    db: Client,
) -> dict[str, Any]:
    # The model's structure goes through the same sanitiser as schedule_workout
    # instead of being stored verbatim.
    if "structure" in args:
        args = {**args, "structure": _sanitize_workout_structure(args.get("structure"))}
        if not args["structure"]:
            args.pop("structure")
    if args.get("title") is not None:
        args = {**args, "title": str(args["title"])[:120]}
    return workout_data.update_planned_workout_sync(db, athlete_id, args)


def handle_delete_planned_workout(
    args: dict[str, Any],
    *,
    athlete_id: str,
    db: Client,
) -> dict[str, Any]:
    return workout_data.delete_planned_workout_sync(db, athlete_id, args)


def handle_copy_planned_workout(
    args: dict[str, Any],
    *,
    athlete_id: str,
    db: Client,
) -> dict[str, Any]:
    return session_reference.copy_planned_workout(db, athlete_id, args)


def handle_list_planned_workouts(
    args: dict[str, Any],
    *,
    athlete_id: str,
    db: Client,
) -> dict[str, Any]:
    return workout_data.list_planned_workouts_compact(db, athlete_id, args)


def handle_get_training_load_series(
    args: dict[str, Any],
    *,
    athlete_id: str,
    db: Client,
) -> dict[str, Any]:
    return workout_data.get_training_load_series(db, athlete_id, args)


def handle_get_biometrics_for_dates(
    args: dict[str, Any],
    *,
    athlete_id: str,
    db: Client,
) -> dict[str, Any]:
    return workout_data.get_biometrics_for_dates(db, athlete_id, args)


def handle_summarize_workouts(
    args: dict[str, Any],
    *,
    athlete_id: str,
    db: Client,
) -> dict[str, Any]:
    return workout_data.summarize_workouts(db, athlete_id, args)


def handle_compare_workouts(
    args: dict[str, Any],
    *,
    athlete_id: str,
    db: Client,
) -> dict[str, Any]:
    return workout_data.compare_workouts(db, athlete_id, args)


# --- Gemini tool declarations ---

_simulate_decl = types.FunctionDeclaration(
    name="simulate_training_impact",
    description=(
        "Project the athlete's CTL, ATL, and TSB (Form) on a target calendar date after "
        "assuming they complete a given TSS load today. Future days until the target "
        "assume 0 TSS. Use for all 'what if' readiness questions."
    ),
    parameters=types.Schema(
        type=types.Type.OBJECT,
        properties={
            "target_tss": types.Schema(type=types.Type.INTEGER, description="TSS to assume for today"),
            "target_date": types.Schema(
                type=types.Type.STRING,
                description="ISO date (YYYY-MM-DD) for the projection endpoint",
            ),
        },
        required=["target_tss", "target_date"],
    ),
)

_schedule_decl = types.FunctionDeclaration(
    name="schedule_workout",
    description=(
        "Build a structured workout and write it to the athlete's training_plans calendar. "
        "Garmin device push is stubbed until the integration is live."
    ),
    parameters=types.Schema(
        type=types.Type.OBJECT,
        properties={
            "duration_minutes": types.Schema(type=types.Type.INTEGER),
            "focus_zone": types.Schema(
                type=types.Type.STRING,
                enum=list(FOCUS_ZONES),
            ),
            "date": types.Schema(
                type=types.Type.STRING,
                description=(
                    "Planned date ISO YYYY-MM-DD. Resolve relative dates from the athlete-local "
                    "current_local_date/current_local_datetime in SYSTEM CONTEXT; tomorrow is "
                    "current_local_date + 1 calendar day."
                ),
            ),
            "sport": types.Schema(
                type=types.Type.STRING,
                description="run, bike, swim, row, strength, mobility, or other. (default other)",
            ),
            "structure": types.Schema(
                type=types.Type.ARRAY,
                description=(
                    "The workout's blocks in order. Required whenever the session has intervals, so the "
                    "plan shows them: e.g. '8 x 1:30 hard / 1:30 easy' = Warmup, then a 'Main Set' with "
                    "repeat=8 and sub_intervals [Work 1.5 min, Recovery 1.5 min], then Cooldown. Minutes "
                    "may be decimals (1:30 = 1.5). Strength / mobility: leave empty (one Z1 block is used)."
                ),
                items=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "name": types.Schema(
                            type=types.Type.STRING,
                            description="'Warmup', 'Main Set', 'Cooldown', or a step name",
                        ),
                        "duration_minutes": types.Schema(type=types.Type.NUMBER),
                        "repeat": types.Schema(
                            type=types.Type.INTEGER,
                            description="Repeat the sub_intervals this many times (e.g. 8 for 8 x 1:30).",
                        ),
                        "description": types.Schema(type=types.Type.STRING),
                        "target_power_percent_ftp": types.Schema(type=types.Type.INTEGER),
                        "target_hr_zone": types.Schema(type=types.Type.INTEGER),
                        "sub_intervals": types.Schema(
                            type=types.Type.ARRAY,
                            description="Optional nested intervals (e.g., 6x 3min Work / 1min Recovery).",
                            items=types.Schema(
                                type=types.Type.OBJECT,
                                properties={
                                    "name": types.Schema(
                                        type=types.Type.STRING,
                                        description="'Work' or 'Recovery'",
                                    ),
                                    "duration_minutes": types.Schema(type=types.Type.NUMBER),
                                    "target_power_percent_ftp": types.Schema(type=types.Type.INTEGER),
                                    "target_hr_zone": types.Schema(type=types.Type.INTEGER),
                                },
                            ),
                        ),
                    },
                ),
            ),
            "markdown_notes": types.Schema(
                type=types.Type.STRING,
                description=(
                    "Required GFM pipe table for the Training Plan Prescription UI. "
                    "Columns: Phase | Duration | Intensity | Target. "
                    "Use real line breaks between rows (not escaped \\n). "
                    "Table only—no prose. Must match structure blocks."
                ),
            ),
        },
        required=["duration_minutes", "focus_zone", "date"],
    ),
)
_schedule_decl.parameters.properties["weekday"] = types.Schema(
    type=types.Type.STRING,
    description=(
        "The weekday of `date` (e.g. 'Tuesday'), as a check: the session is rejected if it doesn't "
        "match the date, so off-by-one dates can't slip in."
    ),
)
_schedule_decl.parameters.properties["title"] = types.Schema(
    type=types.Type.STRING,
    description="Optional session name, e.g. the name used in the athlete's own plan ('Steady state 2x30').",
)

SCHEDULE_MANY_MAX = 40

# Batch items: the single-session schema with `weekday` required (checked against the date).
_schedule_many_item = types.Schema(
    type=types.Type.OBJECT,
    properties=dict(_schedule_decl.parameters.properties),
    required=["duration_minutes", "focus_zone", "date", "weekday"],
)

_schedule_many_decl = types.FunctionDeclaration(
    name="schedule_workouts",
    description=(
        "Schedule several planned sessions in one call (a few sessions or a short block you are "
        "writing yourself; to put a plan the athlete shared into the calendar, use import_plan). "
        "Use this instead of many schedule_workout calls "
        f"whenever there are more than 2 sessions. Up to {SCHEDULE_MANY_MAX} per call; call it "
        "again for the rest. Each item takes the same fields as schedule_workout. Leave rest "
        "days out (don't schedule a 'Rest' session); keep the plan's own session names as title."
    ),
    parameters=types.Schema(
        type=types.Type.OBJECT,
        properties={
            "workouts": types.Schema(
                type=types.Type.ARRAY,
                description="The sessions to schedule, in date order. Give each one's weekday too.",
                items=_schedule_many_item,
            ),
        },
        required=["workouts"],
    ),
)

_nutrition_decl = types.FunctionDeclaration(
    name="calculate_nutrition",
    description=(
        "Estimate energy (kJ) and carbohydrate/fluid targets for a planned effort using "
        "TSS, duration, and CTL as an engine-size proxy. Use for all fueling questions."
    ),
    parameters=types.Schema(
        type=types.Type.OBJECT,
        properties={
            "estimated_duration_minutes": types.Schema(type=types.Type.INTEGER),
            "estimated_tss": types.Schema(type=types.Type.INTEGER),
        },
        required=["estimated_duration_minutes", "estimated_tss"],
    ),
)

_save_memory_decl = types.FunctionDeclaration(
    name="save_memory",
    description=(
        "Save an important long-term fact about the athlete to persistent memory. "
        "Use proactively when the athlete reveals a specific race goal or target date, "
        "an injury or physical limitation, a dietary restriction, equipment preference, "
        "or a significant performance milestone. Call once per distinct fact."
    ),
    parameters=types.Schema(
        type=types.Type.OBJECT,
        properties={
            "content": types.Schema(
                type=types.Type.STRING,
                description="A concise statement of the fact to remember (max 200 chars).",
            ),
        },
        required=["content"],
    ),
)

_update_memory_decl = types.FunctionDeclaration(
    name="update_memory",
    description=(
        "Update an existing coach memory by id. Use this when the athlete corrects previously saved "
        "information (e.g. correcting a race date from May 28 to June 28). Prefer calling list_memories "
        "first to get the correct memory id."
    ),
    parameters=types.Schema(
        type=types.Type.OBJECT,
        properties={
            "memory_id": types.Schema(type=types.Type.STRING, description="coach_memories.id to update"),
            "content": types.Schema(type=types.Type.STRING, description="New memory content (max ~200 chars recommended)"),
            "memory_type": types.Schema(type=types.Type.STRING, description="Optional type, e.g. 'race' or 'note'"),
            "entity_key": types.Schema(type=types.Type.STRING, description="Optional normalized key for upserts"),
            "event_date": types.Schema(type=types.Type.STRING, description="Optional ISO date YYYY-MM-DD"),
        },
        required=["memory_id"],
    ),
)

_list_memories_decl = types.FunctionDeclaration(
    name="list_memories",
    description="List recent coach memories for the athlete. Use to disambiguate when multiple races exist.",
    parameters=types.Schema(
        type=types.Type.OBJECT,
        properties={
            "memory_type": types.Schema(type=types.Type.STRING, description="Optional filter, e.g. 'race' or 'note'"),
            "limit": types.Schema(type=types.Type.INTEGER, description="Max rows (default 50)"),
        },
        required=[],
    ),
)

_clear_training_plans_decl = types.FunctionDeclaration(
    name="clear_training_plans",
    description=(
        "Replace planned sessions in a date range. Only when the athlete wants sessions replaced or "
        "removed; never to add sessions (schedule_workouts adds alongside what's there). Unless the "
        "athlete explicitly asked to clear/delete, it only takes effect for the days you then "
        "schedule new sessions on, so days you don't reschedule keep their sessions."
    ),
    parameters=types.Schema(
        type=types.Type.OBJECT,
        properties={
            "start_date": types.Schema(type=types.Type.STRING, description="ISO date YYYY-MM-DD (inclusive)"),
            "end_date": types.Schema(type=types.Type.STRING, description="ISO date YYYY-MM-DD (inclusive)"),
        },
        required=["start_date", "end_date"],
    ),
)

_import_plan_decl = types.FunctionDeclaration(
    name="import_plan",
    description=(
        "Put a training plan the athlete shared in this chat (Word, Excel, PDF or photo) into their "
        "calendar, all at once: a dedicated reader turns the whole plan into sessions, checks them "
        "and saves them, replacing planned (not done) sessions on the dates the plan covers. Use it "
        "whenever the athlete asks to add / import / fill in / redo weeks from a plan they shared, "
        "including follow-ups like 'now do December' or 'it's still wrong, redo it'. Call it right "
        "away; don't ask for confirmation and don't use schedule_workouts for this. Up to 62 days "
        "per call. The result says what was saved; describe only that."
    ),
    parameters=types.Schema(
        type=types.Type.OBJECT,
        properties={
            "start_date": types.Schema(type=types.Type.STRING, description="First date to fill, YYYY-MM-DD."),
            "end_date": types.Schema(type=types.Type.STRING, description="Last date to fill, YYYY-MM-DD."),
            "rules": types.Schema(
                type=types.Type.STRING,
                description=(
                    "Every instruction the athlete gave about how to read the plan, in their words, from "
                    "the whole chat: e.g. 'Cat 1 / cross-train = 90 min cycling on the smart trainer; "
                    "strength is Mon, Tue, Thu only; speed work is rowing'. Include corrections they made."
                ),
            ),
            "document_name": types.Schema(
                type=types.Type.STRING,
                description="Optional: which attached document, when several were shared.",
            ),
        },
        required=["start_date", "end_date", "rules"],
    ),
)

_list_workouts_decl = types.FunctionDeclaration(
    name="list_workouts",
    description=(
        "List completed workouts for the athlete. Returns duration, avg_hr, avg_power_w, TSS, "
        "and strain per row. Use before discussing a specific session; cite session performance "
        "metrics (HR, power, pace, duration) in your reply, not only load scores. "
        "Resolve on_date from athlete-local current_local_date in SYSTEM CONTEXT."
    ),
    parameters=types.Schema(
        type=types.Type.OBJECT,
        properties={
            "on_date": types.Schema(type=types.Type.STRING, description="Single athlete-local day YYYY-MM-DD"),
            "start_date": types.Schema(type=types.Type.STRING),
            "end_date": types.Schema(type=types.Type.STRING),
            "sport": types.Schema(type=types.Type.STRING, description="run, bike, swim, row, etc."),
            "limit": types.Schema(type=types.Type.INTEGER, description="Max rows (default 10, max 25)"),
        },
        required=[],
    ),
)

_get_workout_summary_decl = types.FunctionDeclaration(
    name="get_workout_summary",
    description=(
        "Get coaching summary for one completed workout: duration, avg_hr, avg_power_w, "
        "norm_power_w, HR zone split, TSS, strain. Use when feedback needs zone detail or "
        "when list_workouts is insufficient. No raw streams."
    ),
    parameters=types.Schema(
        type=types.Type.OBJECT,
        properties={
            "workout_id": types.Schema(type=types.Type.STRING),
            "on_date": types.Schema(type=types.Type.STRING, description="Athlete-local date if resolving by day"),
            "sport": types.Schema(type=types.Type.STRING),
            "which": types.Schema(type=types.Type.STRING, description="most_recent or only"),
        },
        required=[],
    ),
)

_get_workout_streams_window_decl = types.FunctionDeclaration(
    name="get_workout_streams_window",
    description=(
        "HR / power / pace / cadence through a recorded workout, for a segment or the whole session "
        "(start_offset_min 0, end_offset_min = its length; windows over 15 min come back as averages "
        "of about 30 s each). Use it whenever the answer depends on how the session went rep by rep or "
        "over time, not only when the athlete names a minute."
    ),
    parameters=types.Schema(
        type=types.Type.OBJECT,
        properties={
            "workout_id": types.Schema(type=types.Type.STRING),
            "start_offset_min": types.Schema(type=types.Type.NUMBER),
            "end_offset_min": types.Schema(type=types.Type.NUMBER),
            "center_min": types.Schema(type=types.Type.NUMBER),
            "window_min": types.Schema(type=types.Type.NUMBER),
            "metrics": types.Schema(
                type=types.Type.ARRAY,
                items=types.Schema(type=types.Type.STRING),
                description="hr, power, pace, cadence",
            ),
        },
        required=[],
    ),
)

_log_workout_decl = types.FunctionDeclaration(
    name="log_workout",
    description=(
        "Record a completed workout the athlete already did (past tense). "
        "Writes to workouts table with TSS calculation. Not for future plan entries."
    ),
    parameters=types.Schema(
        type=types.Type.OBJECT,
        properties={
            "sport": types.Schema(type=types.Type.STRING),
            "duration_minutes": types.Schema(type=types.Type.INTEGER),
            "on_date": types.Schema(type=types.Type.STRING, description="Athlete-local date, default today"),
            "start_time_local": types.Schema(type=types.Type.STRING, description="HH:MM local time"),
            "avg_power_w": types.Schema(type=types.Type.INTEGER),
            "norm_power_w": types.Schema(type=types.Type.INTEGER),
            "avg_hr": types.Schema(type=types.Type.INTEGER),
            "max_hr": types.Schema(type=types.Type.INTEGER),
            "distance_m": types.Schema(type=types.Type.NUMBER),
            "avg_pace_sec_km": types.Schema(type=types.Type.INTEGER),
            "title": types.Schema(type=types.Type.STRING),
            "tss": types.Schema(type=types.Type.NUMBER, description="Override only if athlete states TSS"),
            "rpe": types.Schema(
                type=types.Type.NUMBER,
                description="Session RPE 1-10 (how hard it felt), only if the athlete says it",
            ),
        },
        required=["sport", "duration_minutes"],
    ),
)

_update_workout_decl = types.FunctionDeclaration(
    name="update_workout",
    description="Correct fields on an existing completed workout (duration, power, date, etc.).",
    parameters=types.Schema(
        type=types.Type.OBJECT,
        properties={
            "workout_id": types.Schema(type=types.Type.STRING),
            "on_date": types.Schema(type=types.Type.STRING),
            "sport": types.Schema(type=types.Type.STRING),
            "duration_minutes": types.Schema(type=types.Type.INTEGER),
            "avg_power_w": types.Schema(type=types.Type.INTEGER),
            "norm_power_w": types.Schema(type=types.Type.INTEGER),
            "avg_hr": types.Schema(type=types.Type.INTEGER),
            "max_hr": types.Schema(type=types.Type.INTEGER),
            "distance_m": types.Schema(type=types.Type.NUMBER),
            "title": types.Schema(type=types.Type.STRING),
            "tss": types.Schema(type=types.Type.NUMBER),
            "rpe": types.Schema(
                type=types.Type.NUMBER,
                description="Session RPE 1-10 (how hard it felt), only if the athlete says it",
            ),
        },
        required=[],
    ),
)

_log_biometrics_decl = types.FunctionDeclaration(
    name="log_biometrics",
    description=(
        "Save manual sleep, HRV, resting HR, or weight when the athlete reports it and "
        "device data is missing."
    ),
    parameters=types.Schema(
        type=types.Type.OBJECT,
        properties={
            "on_date": types.Schema(type=types.Type.STRING),
            "sleep_duration_min": types.Schema(type=types.Type.INTEGER),
            "sleep_score": types.Schema(type=types.Type.INTEGER),
            "resting_hr": types.Schema(type=types.Type.INTEGER),
            "hrv_rmssd": types.Schema(type=types.Type.NUMBER),
            "weight_kg": types.Schema(type=types.Type.NUMBER),
            "sleep_bedtime": types.Schema(type=types.Type.STRING, description="ISO datetime"),
            "sleep_wakeup": types.Schema(type=types.Type.STRING, description="ISO datetime"),
        },
        required=[],
    ),
)

_get_athlete_zones_decl = types.FunctionDeclaration(
    name="get_athlete_zones",
    description="Fetch HR zone boundaries and FTP/threshold anchors for prescriptions.",
    parameters=types.Schema(type=types.Type.OBJECT, properties={}, required=[]),
)

def _notification_type_schema(what: str, opt: str | None = None) -> types.Schema:
    props = {
        "on": types.Schema(type=types.Type.BOOLEAN, description=f"Whether {what} is on at all"),
        "push": types.Schema(type=types.Type.BOOLEAN, description="Send it as a push notification"),
    }
    if opt:
        props["opt"] = types.Schema(type=types.Type.STRING, description=opt)
    return types.Schema(type=types.Type.OBJECT, description=what, properties=props)


_update_profile_decl = types.FunctionDeclaration(
    name="update_profile",
    description=(
        "Change the athlete's profile and settings, exactly as the Settings screen does: training "
        "anchors (FTP, threshold pace, threshold / max / resting HR, HR zone method), weight, height, "
        "units, time format and notification settings. Pass only the values to change. "
        "Changing FTP or threshold pace re-scores workouts from today on; HR changes recalculate the "
        "zones (returned). Use only when the athlete asked for the change or agreed to the exact "
        "value you proposed. Returns each changed value as from -> to: tell the athlete what changed."
    ),
    parameters=types.Schema(
        type=types.Type.OBJECT,
        properties={
            "ftp_watts": types.Schema(type=types.Type.INTEGER, description="Cycling FTP in watts (20-800)"),
            "threshold_pace": types.Schema(
                type=types.Type.STRING,
                description="Run threshold pace as M:SS per km (metric) or per mile (imperial), e.g. '4:30'",
            ),
            "threshold_hr": types.Schema(type=types.Type.INTEGER, description="Lactate threshold HR, bpm (60-240)"),
            "max_hr": types.Schema(type=types.Type.INTEGER, description="Max HR, bpm (80-250)"),
            "resting_hr": types.Schema(type=types.Type.INTEGER, description="Resting HR, bpm (20-140)"),
            "hr_zone_method": types.Schema(
                type=types.Type.STRING,
                description="How HR zones are computed: lthr (from threshold HR), hrr (heart-rate reserve) or max_hr (% of max)",
            ),
            "weight_kg": types.Schema(type=types.Type.NUMBER, description="Body weight in kg (convert from lb)"),
            "height_cm": types.Schema(type=types.Type.NUMBER, description="Height in cm"),
            "measurement_units": types.Schema(type=types.Type.STRING, description="metric or imperial"),
            "time_format": types.Schema(type=types.Type.STRING, description="12h or 24h"),
            "notifications": types.Schema(
                type=types.Type.OBJECT,
                description="Notification types to change; leave out the ones that stay the same",
                properties={
                    "debrief": _notification_type_schema(
                        "post-workout debriefs", "When: 'now' (right after the workout) or 'evening'"
                    ),
                    "reply": _notification_type_schema("coach replies that finish after the athlete left the chat"),
                    "ready": _notification_type_schema("the morning readiness message"),
                    "weekly": _notification_type_schema("the weekly summary", "Day: 'Sun' or 'Mon'"),
                    "sync": _notification_type_schema("device sync problems"),
                },
            ),
            "quiet_hours": types.Schema(
                type=types.Type.OBJECT,
                description="Quiet hours (no notifications)",
                properties={
                    "on": types.Schema(type=types.Type.BOOLEAN),
                    "from": types.Schema(type=types.Type.STRING, description="Start, HH:MM 24-hour"),
                    "to": types.Schema(type=types.Type.STRING, description="End, HH:MM 24-hour"),
                },
            ),
        },
        required=[],
    ),
)

_update_planned_workout_decl = types.FunctionDeclaration(
    name="update_planned_workout",
    description=(
        "Reschedule or edit one future planned workout on the calendar (one call per session). "
        "A session's length is the sum of its blocks: to change the length, send `structure` with "
        "the block lengths edited. TSS is always computed by the server; don't send it. Check the "
        "returned `plan` (structure and duration_min) before telling the athlete it changed."
    ),
    parameters=types.Schema(
        type=types.Type.OBJECT,
        properties={
            "plan_id": types.Schema(type=types.Type.STRING),
            "on_date": types.Schema(type=types.Type.STRING),
            "sport": types.Schema(type=types.Type.STRING),
            "new_date": types.Schema(type=types.Type.STRING),
            "duration_minutes": types.Schema(
                type=types.Type.INTEGER,
                description=(
                    "Prefer editing `structure` instead; with `structure` this is ignored (the blocks "
                    "decide the length). Fallback only, for sessions with no blocks or a single "
                    "steady block: the main block is re-timed to fit. On error "
                    "cannot_resize_blocks, send the full new `structure`."
                ),
            ),
            "title": types.Schema(type=types.Type.STRING),
            "focus_zone": types.Schema(type=types.Type.STRING),
            "structure": types.Schema(
                type=types.Type.ARRAY,
                items=types.Schema(type=types.Type.OBJECT),
                description=(
                    "The session's full new block list (same shape as the plan's current blocks, each "
                    "with duration_minutes). The session lasts as long as these blocks add up to."
                ),
            ),
        },
        required=[],
    ),
)

_delete_planned_workout_decl = types.FunctionDeclaration(
    name="delete_planned_workout",
    description="Remove one future planned workout from the calendar.",
    parameters=types.Schema(
        type=types.Type.OBJECT,
        properties={
            "plan_id": types.Schema(type=types.Type.STRING),
            "on_date": types.Schema(type=types.Type.STRING),
            "sport": types.Schema(type=types.Type.STRING),
        },
        required=[],
    ),
)

_copy_planned_workout_decl = types.FunctionDeclaration(
    name="copy_planned_workout",
    description=(
        "Copy a planned session from one day to another exactly: same blocks, targets, notes, title and "
        "length. Use this when the athlete wants a session to be the same as, match or repeat one from "
        "another day; don't rebuild it with schedule_workout or update_planned_workout. The source may be "
        "past or completed. target_date must be a day the athlete named (or today when today has a session "
        "of that sport to replace); if they didn't say which day, ask instead of guessing. An open session "
        "of the same sport on target_date is replaced. If the athlete also wants a change, copy first, then "
        "update_planned_workout with just that change, and say what differs from the original."
    ),
    parameters=types.Schema(
        type=types.Type.OBJECT,
        properties={
            "source_date": types.Schema(type=types.Type.STRING, description="Day to copy from, YYYY-MM-DD."),
            "target_date": types.Schema(type=types.Type.STRING, description="Day to copy to (today or later), YYYY-MM-DD."),
            "sport": types.Schema(type=types.Type.STRING, description="Which sport, if source_date has several sessions."),
            "source_plan_id": types.Schema(type=types.Type.STRING, description="Instead of source_date, when several match."),
            "target_plan_id": types.Schema(
                type=types.Type.STRING, description="Which session on target_date to replace, when several match."
            ),
            "keep_existing": types.Schema(
                type=types.Type.BOOLEAN, description="True to add it next to the sessions already on target_date."
            ),
        },
        required=["target_date"],
    ),
)

_list_planned_workouts_decl = types.FunctionDeclaration(
    name="list_planned_workouts",
    description=(
        "List planned sessions on the training calendar for any date range, past or future, with their "
        "exact blocks. Past and completed sessions are included: this is where to read what was planned "
        "on an earlier day. Defaults to the next 7 days."
    ),
    parameters=types.Schema(
        type=types.Type.OBJECT,
        properties={
            "start_date": types.Schema(type=types.Type.STRING, description="ISO date YYYY-MM-DD"),
            "end_date": types.Schema(type=types.Type.STRING, description="ISO date YYYY-MM-DD"),
        },
        required=[],
    ),
)

_get_training_load_series_decl = types.FunctionDeclaration(
    name="get_training_load_series",
    description=(
        "Fetch PMC history (daily TSS, CTL, ATL, TSB) for coaching load trends. "
        "Default last 42 days."
    ),
    parameters=types.Schema(
        type=types.Type.OBJECT,
        properties={
            "start_date": types.Schema(type=types.Type.STRING),
            "end_date": types.Schema(type=types.Type.STRING),
        },
        required=[],
    ),
)

_get_biometrics_for_dates_decl = types.FunctionDeclaration(
    name="get_biometrics_for_dates",
    description=(
        "Fetch sleep, HRV, recovery, and strain for specific dates (max 7). "
        "Use to tie workout days to recovery context."
    ),
    parameters=types.Schema(
        type=types.Type.OBJECT,
        properties={
            "dates": types.Schema(
                type=types.Type.ARRAY,
                items=types.Schema(type=types.Type.STRING),
                description="ISO dates YYYY-MM-DD",
            ),
        },
        required=["dates"],
    ),
)

_summarize_workouts_decl = types.FunctionDeclaration(
    name="summarize_workouts",
    description=(
        "Roll up completed workouts for a week/month or date range: total TSS, hours, "
        "sport mix, and hardest session."
    ),
    parameters=types.Schema(
        type=types.Type.OBJECT,
        properties={
            "period": types.Schema(
                type=types.Type.STRING,
                description="Shorthand: week or month (athlete-local)",
            ),
            "start_date": types.Schema(type=types.Type.STRING),
            "end_date": types.Schema(type=types.Type.STRING),
            "sport": types.Schema(type=types.Type.STRING),
        },
        required=[],
    ),
)

_compare_workouts_decl = types.FunctionDeclaration(
    name="compare_workouts",
    description=(
        "Side-by-side comparison of two completed workouts (same sport preferred). "
        "Returns summaries and numeric deltas (B minus A)."
    ),
    parameters=types.Schema(
        type=types.Type.OBJECT,
        properties={
            "workout_id_a": types.Schema(type=types.Type.STRING),
            "workout_id_b": types.Schema(type=types.Type.STRING),
            "workout_id": types.Schema(
                type=types.Type.STRING,
                description="Alias for workout_id_a",
            ),
        },
        required=["workout_id_b"],
    ),
)

def handle_internal_scratchpad(
    args: dict[str, Any],
    *,
    athlete_id: str,
    db: Client,
) -> dict[str, Any]:
    """
    Sinks internal AI reasoning and planning into a tool call to hide it from the user.
    """
    logger.debug("[coach_tools] scratchpad recorded")
    return {"status": "success", "message": "Thought recorded in scratchpad."}


_scratchpad_decl = types.FunctionDeclaration(
    name="internal_scratchpad",
    description=(
        "Use this tool to record your internal reasoning, planning, and draft responses. "
        "Content sent here will be hidden from the user. Use this BEFORE calling other tools "
        "or generating your final message to the athlete."
    ),
    parameters=types.Schema(
        type=types.Type.OBJECT,
        properties={
            "thought": types.Schema(
                type=types.Type.STRING,
                description="Your detailed reasoning, step-by-step plan, or draft content.",
            ),
        },
        required=["thought"],
    ),
)

_web_search_decl = types.FunctionDeclaration(
    name="web_search",
    description=(
        "Search the web. Returns titles, URLs and short snippets only (no page contents). "
        "Use for weather forecasts, race course details, and exact product nutrition facts."
    ),
    parameters=types.Schema(
        type=types.Type.OBJECT,
        properties={
            "query": types.Schema(type=types.Type.STRING, description="Search query"),
            "max_results": types.Schema(type=types.Type.INTEGER, description="Results to return (default 5, max 8)"),
            "time_range": types.Schema(
                type=types.Type.STRING,
                description="Optional recency filter: day, week, month or year",
            ),
        },
        required=["query"],
    ),
)

TOOLS: list[types.Tool] = [
    types.Tool(function_declarations=[
        _simulate_decl, 
        _schedule_decl, 
        _schedule_many_decl,
        _nutrition_decl, 
        _clear_training_plans_decl,
        _import_plan_decl,
        _list_workouts_decl,
        _get_workout_summary_decl,
        _get_workout_streams_window_decl,
        _log_workout_decl,
        _update_workout_decl,
        _log_biometrics_decl,
        _get_athlete_zones_decl,
        _update_profile_decl,
        _update_planned_workout_decl,
        _delete_planned_workout_decl,
        _copy_planned_workout_decl,
        _list_planned_workouts_decl,
        _get_training_load_series_decl,
        _get_biometrics_for_dates_decl,
        _summarize_workouts_decl,
        _compare_workouts_decl,
        _save_memory_decl,
        _list_memories_decl,
        _update_memory_decl,
        _scratchpad_decl
    ]),
    # No google_search tool: Google Search grounding sends the conversation to Google. The
    # coach searches only through the self-hosted SearXNG web_search tool (tools_for_models_all).
]


def search_grounding_available(model: str | None) -> bool:
    """Google Search grounding is never used (it would send the athlete's conversation to
    Google). Kept so callers and tests have one place to ask; always False."""
    return False


def has_native_thinking(model: str | None) -> bool:
    """Gemini 3+ models reason natively, so the internal_scratchpad tool only adds a full
    model round trip (~10-20s) per turn without improving the answer. The self-hosted chat
    model (CHAT_MODEL) is a reasoning model too."""
    from app.services.llm_provider import is_chat_openai_model

    return (model or "").strip().lower().startswith("gemini-3") or is_chat_openai_model(model)


def scratchpad_dropped(models: list[str]) -> bool:
    """True when every candidate model reasons natively (see has_native_thinking)."""
    return bool(models) and all(has_native_thinking(m) for m in models)


# Tools that only read: all a read-only turn (a system-written prompt) is offered.
READ_ONLY_TOOL_NAMES = frozenset({
    "simulate_training_impact", "calculate_nutrition", "web_search", "list_workouts", "get_workout_summary",
    "get_workout_streams_window", "get_athlete_zones", "list_planned_workouts", "get_training_load_series",
    "get_biometrics_for_dates", "summarize_workouts", "compare_workouts", "list_memories", "internal_scratchpad",
})


def tools_for_models(models: list[str], read_only: bool = False) -> list[types.Tool]:
    """tools_for_models_all; with read_only, only the READ_ONLY_TOOL_NAMES functions."""
    tools = tools_for_models_all(models)
    if not read_only:
        return tools
    out: list[types.Tool] = []
    for t in tools:
        decls = getattr(t, "function_declarations", None)
        if decls:
            kept = [d for d in decls if d.name in READ_ONLY_TOOL_NAMES]
            if kept:
                out.append(types.Tool(function_declarations=kept))
        else:
            out.append(t)
    return out


def tools_for_models_all(models: list[str]) -> list[types.Tool]:
    """TOOLS, adjusted for the candidate models (the primary and fallback share one request
    config).
    - Adds the SearXNG-backed web_search function when SEARXNG_URL is set (the only search;
      Google Search grounding is never offered).
    - If all reason natively, drop internal_scratchpad to save a model round trip.
    """
    drop_scratchpad = scratchpad_dropped(models)
    decls = [
        d
        for t in TOOLS
        for d in (getattr(t, "function_declarations", None) or [])
        if not (drop_scratchpad and d.name == "internal_scratchpad")
    ]
    if (settings.SEARXNG_URL or "").strip():
        decls.append(_web_search_decl)
    return [types.Tool(function_declarations=decls)]


ToolHandler = Callable[[dict[str, Any], str, Client], dict[str, Any]]


def _import_plan_without_conversation(args: dict[str, Any], athlete_id: str, db: Client) -> dict[str, Any]:
    from app.services import plan_import  # plan_import imports this module

    return plan_import.run_import(args, athlete_id=athlete_id, db=db, history=[], current_message="")

TOOL_HANDLERS: dict[str, ToolHandler] = {
    "simulate_training_impact": lambda args, aid, db: handle_simulate_training_impact(args, athlete_id=aid, db=db),
    "schedule_workout": lambda args, aid, db: handle_schedule_workout(args, athlete_id=aid, db=db),
    "schedule_workouts": lambda args, aid, db: handle_schedule_workouts(args, athlete_id=aid, db=db),
    "calculate_nutrition": lambda args, aid, db: handle_calculate_nutrition(args, athlete_id=aid, db=db),
    "web_search": lambda args, aid, db: handle_web_search(args, athlete_id=aid, db=db),
    "clear_training_plans": lambda args, aid, db: handle_clear_training_plans(args, athlete_id=aid, db=db),
    # The coach loop calls plan_import.run_import itself (it passes the conversation, where the
    # plan document lives); this entry is for callers without one.
    "import_plan": lambda args, aid, db: _import_plan_without_conversation(args, aid, db),
    "list_workouts": lambda args, aid, db: handle_list_workouts(args, athlete_id=aid, db=db),
    "get_workout_summary": lambda args, aid, db: handle_get_workout_summary(args, athlete_id=aid, db=db),
    "get_workout_streams_window": lambda args, aid, db: handle_get_workout_streams_window(args, athlete_id=aid, db=db),
    "log_workout": lambda args, aid, db: handle_log_workout(args, athlete_id=aid, db=db),
    "update_workout": lambda args, aid, db: handle_update_workout(args, athlete_id=aid, db=db),
    "log_biometrics": lambda args, aid, db: handle_log_biometrics(args, athlete_id=aid, db=db),
    "get_athlete_zones": lambda args, aid, db: handle_get_athlete_zones(args, athlete_id=aid, db=db),
    "update_profile": lambda args, aid, db: handle_update_profile(args, athlete_id=aid, db=db),
    "update_planned_workout": lambda args, aid, db: handle_update_planned_workout(args, athlete_id=aid, db=db),
    "delete_planned_workout": lambda args, aid, db: handle_delete_planned_workout(args, athlete_id=aid, db=db),
    "copy_planned_workout": lambda args, aid, db: handle_copy_planned_workout(args, athlete_id=aid, db=db),
    "list_planned_workouts": lambda args, aid, db: handle_list_planned_workouts(args, athlete_id=aid, db=db),
    "get_training_load_series": lambda args, aid, db: handle_get_training_load_series(args, athlete_id=aid, db=db),
    "get_biometrics_for_dates": lambda args, aid, db: handle_get_biometrics_for_dates(args, athlete_id=aid, db=db),
    "summarize_workouts": lambda args, aid, db: handle_summarize_workouts(args, athlete_id=aid, db=db),
    "compare_workouts": lambda args, aid, db: handle_compare_workouts(args, athlete_id=aid, db=db),
    "save_memory": lambda args, aid, db: handle_save_memory(args, athlete_id=aid, db=db),
    "list_memories": lambda args, aid, db: handle_list_memories(args, athlete_id=aid, db=db),
    "update_memory": lambda args, aid, db: handle_update_memory(args, athlete_id=aid, db=db),
    "internal_scratchpad": lambda args, aid, db: handle_internal_scratchpad(args, athlete_id=aid, db=db),
}


def parse_function_args(fc: types.FunctionCall) -> dict[str, Any]:
    """Normalize Gemini function args to a dict."""
    raw = fc.args
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:  # expected: malformed tool args from the model
            return {}
    # Some SDK versions expose mapping-like objects
    try:
        return dict(raw)  # type: ignore[arg-type]
    except Exception:  # expected: args object not mapping-like
        return {}
