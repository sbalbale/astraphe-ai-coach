"""Past sessions the athlete points at by date ("same as December 3rd").

Prod, 2026-12-15: asked to make today's session the same as December 3rd's, the coach rebuilt it
three times from a saved note and from the athlete's own description, and called each one a match.
The planned entry was in training_plans the whole time, but nothing showed it to the model and
nothing compared the result with it. So here the backend:

1. reads the planned session and the recorded workout for a past date the message names and
   gives both to the model,
2. copies a session block for block (copy_planned_workout), so no model retypes it, and
3. compares what was saved with the session it was meant to match.
"""
from __future__ import annotations

import copy
import json
import re
from datetime import date, timedelta
from typing import Any

from app.services.coach_workout_data import (
    _EDITABLE_PLAN_STATUSES,
    _plan_status,
    normalize_coach_sport,
    format_workout_summary,
    parse_coach_date,
    plan_row_length_and_tss,
    query_planned_workouts,
    query_workouts,
)
from app.services.time_utils import athlete_local_date, with_duration_text

MAX_REFERENCED_DATES = 3
REFERENCE_MAX_AGE_DAYS = 180

_MONTHS = {
    m: i
    for i, names in enumerate(
        (
            ("january", "jan"), ("february", "feb"), ("march", "mar"), ("april", "apr"), ("may",),
            ("june", "jun"), ("july", "jul"), ("august", "aug"), ("september", "sept", "sep"),
            ("october", "oct"), ("november", "nov"), ("december", "dec"),
        ),
        start=1,
    )
    for m in names
}
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_MONTH = "(?:" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + r")\.?"
_DATE_RE = re.compile(
    r"\b(?P<iso>\d{4}-\d{2}-\d{2})\b"
    rf"|\b(?P<mon1>{_MONTH})\s+(?P<day1>\d{{1,2}})(?:st|nd|rd|th)?\b(?!:)"
    rf"|\b(?P<day2>\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?(?P<mon2>{_MONTH})(?!\w)"
    # 12/3 as month/day; not 6x2'/1', 8/10 effort or 24/26/24/26 spm.
    r"|(?<![\d/.'’])(?P<mon3>\d{1,2})/(?P<day3>\d{1,2})(?![\d/'’])(?!\s*(?:rpe|effort|mile|spm|min|pain))"
    r"|\bthe\s+(?P<day4>\d{1,2})(?:st|nd|rd|th)\b(?!\s+(?:rep|set|interval|block|piece|round|week|time|one|place|mile|km|minute|lap)s?\b)"
    r"|\b(?P<yesterday>yesterday)\b"
    rf"|\blast\s+(?P<weekday>{'|'.join(_WEEKDAYS)})\b",
    re.IGNORECASE,
)
# The words just before a date that make that day the template: "same as on <date>",
# "match <date>", "copy the session from <date>".
_TEMPLATE_BEFORE_RE = re.compile(
    r"(?:\bsame\b[^.?!\n]{0,60}\bas|\bmatch(?:es|ing)?|\bidentical to|\b(?:copy|repeat|redo|duplicate)\b[^.?!\n]{0,40}\bfrom)"
    r"(?:\s+[\w'’]+){0,4}\s*$",
    re.IGNORECASE,
)
# The athlete wants that session, but changed: a difference is then expected.
_WITH_CHANGES_RE = re.compile(
    r"\b(but|except|instead|without|longer|shorter|harder|easier|add|fewer|less|more|plus|minus|drop|skip|extra)\b",
    re.IGNORECASE,
)


def _most_recent(today: date, month: int, day: int) -> date | None:
    for year in (today.year, today.year - 1):
        try:
            d = date(year, month, day)
        except ValueError:
            continue
        if d <= today:
            return d
    return None


def _resolve(m: re.Match[str], today: date) -> date | None:
    g = m.groupdict()
    if g["iso"]:
        try:
            return date.fromisoformat(g["iso"])
        except ValueError:
            return None
    for mon, day in ((g["mon1"], g["day1"]), (g["mon2"], g["day2"])):
        if mon and day:
            return _most_recent(today, _MONTHS[mon.lower().rstrip(".")], int(day))
    if g["mon3"]:
        return _most_recent(today, int(g["mon3"]), int(g["day3"]))
    if g["day4"]:
        # "the 3rd" on the 15th is this month's. A day still to come is left alone: it is as
        # likely the day to schedule on as last month's session.
        day = int(g["day4"])
        return _most_recent(today, today.month, day) if day <= today.day else None
    if g["yesterday"]:
        return today - timedelta(days=1)
    if g["weekday"]:
        back = (today.weekday() - _WEEKDAYS.index(g["weekday"].lower())) % 7
        return today - timedelta(days=back or 7)
    return None


def referenced_past_dates(message: str, today: date) -> list[date]:
    """Past days the message names, in order, without repeats."""
    out: list[date] = []
    for m in _DATE_RE.finditer(message or ""):
        d = _resolve(m, today)
        if d and d < today and (today - d).days <= REFERENCE_MAX_AGE_DAYS and d not in out:
            out.append(d)
    return out[:MAX_REFERENCED_DATES]


def template_date(message: str, today: date) -> date | None:
    """The one past day the athlete asked to match, or None (no day, or several)."""
    found = {
        d
        for m in _DATE_RE.finditer(message or "")
        if _TEMPLATE_BEFORE_RE.search(message[: m.start()])
        and (d := _resolve(m, today))
        and d < today
    }
    return next(iter(found)) if len(found) == 1 else None


def wants_changes(message: str) -> bool:
    return bool(_WITH_CHANGES_RE.search(message or ""))


def _blocks(row: dict[str, Any]) -> list[dict[str, Any]]:
    s = row.get("structure")
    return [b for b in s if isinstance(b, dict)] if isinstance(s, list) else []


def _num(v: Any) -> float | None:
    try:
        return round(float(v), 2) if v is not None else None
    except (TypeError, ValueError):
        return None


def block_signature(row: dict[str, Any]) -> list[tuple[Any, ...]]:
    """Each block's length and targets, in order. Names and cues may differ; these may not."""
    out: list[tuple[Any, ...]] = []
    for b in _blocks(row):
        subs = tuple(block_signature({"structure": b.get("sub_intervals")}))
        out.append(
            (
                _num(b.get("duration_minutes")),
                # 0 and missing both mean no target (the app's editor writes either).
                _num(b.get("target_power_percent_ftp")) or None,
                _num(b.get("target_hr_zone")) or None,
                subs,
            )
        )
    return out


def describe_session(db: Any, athlete_id: str, row: dict[str, Any]) -> str:
    from app.services.coach_tools import prescription_table

    minutes, tss = plan_row_length_and_tss(db, athlete_id, row)
    blocks = _blocks(row)
    head = (
        f"{row.get('title') or 'Session'} ({row.get('sport')}, plan_id {row.get('id')}, {_plan_status(row)}): "
        f"{len(blocks)} blocks, {minutes} min, {tss} TSS"
    )
    return f"{head}\n{prescription_table(blocks) or '(no blocks saved)'}"


def _recorded(db: Any, athlete_id: str, day: date) -> str:
    try:
        rows = [r for r in query_workouts(db, athlete_id, on_date=day) if isinstance(r, dict)]
    except Exception:
        return "could not be read; call list_workouts"
    if not rows:
        return "none"
    return "\n".join(
        json.dumps(
            with_duration_text({k: v for k, v in format_workout_summary(r).items() if v is not None}),
            ensure_ascii=False, default=str,
        )
        for r in rows
    )


def referenced_sessions_note(db: Any, athlete_id: str, message: str, today: date) -> str | None:
    """What was planned (block by block) and what was recorded on the past days the message names."""
    parts: list[str] = []
    for d in referenced_past_dates(message, today):
        try:
            rows = query_planned_workouts(db, athlete_id, d, d)
        except Exception:
            continue
        rows = [r for r in rows if isinstance(r, dict)]
        body = "\n\n".join(describe_session(db, athlete_id, r) for r in rows) or "No planned session is saved for this day."
        parts.append(f"{d:%A} {d.isoformat()}\nPLANNED:\n{body}\nRECORDED: {_recorded(db, athlete_id, d)}")
    if not parts:
        return None
    return (
        "[SESSIONS ON THE PAST DAYS THE ATHLETE NAMED: read from the database just now. They outrank memories, "
        "earlier chat and your own recollection. PLANNED is the prescription, RECORDED what was done; don't mix "
        "them up. For how the reps went, call get_workout_streams_window. To put a planned session on "
        "another day unchanged, call copy_planned_workout: never rebuild it by hand.]\n" + "\n\n".join(parts)
    )


def template_mismatch(
    db: Any, athlete_id: str, source_day: date, changed_dates: list[str], today: date
) -> dict[str, str] | None:
    """After this turn's changes: {"note", "short"} when no session on the changed days has the
    same blocks as the one on `source_day`. None when one does, or there is nothing to compare."""
    try:
        sources = [r for r in query_planned_workouts(db, athlete_id, source_day, source_day) if isinstance(r, dict)]
        days = sorted({date.fromisoformat(d) for d in changed_dates if date.fromisoformat(d) >= today})
        saved = [
            r for d in days for r in query_planned_workouts(db, athlete_id, d, d)
            if isinstance(r, dict) and _plan_status(r) in _EDITABLE_PLAN_STATUSES
        ]
    except Exception:
        return None
    sources = [r for r in sources if _blocks(r)]
    sports = {r.get("sport") for r in sources}
    saved = [r for r in saved if r.get("sport") in sports]
    if not sources or not saved:
        return None
    wanted = [block_signature(r) for r in sources]
    if any(block_signature(r) in wanted for r in saved):
        return None
    source = next(r for r in sources if r.get("sport") == saved[0].get("sport"))
    (s_min, s_tss), (n_min, n_tss) = (plan_row_length_and_tss(db, athlete_id, r) for r in (source, saved[0]))
    return {
        "note": (
            f"[SYSTEM] Compared block by block, what you saved does NOT match {source_day.isoformat()}.\n\n"
            f"PLANNED ON {source_day.isoformat()}:\n{describe_session(db, athlete_id, source)}\n\n"
            f"SAVED NOW ({saved[0].get('planned_date')}):\n{describe_session(db, athlete_id, saved[0])}\n\n"
            "If the athlete wants the same session, call copy_planned_workout now. If they asked for "
            "specific changes, keep only those and say exactly what differs. Never call it a match."
        ),
        "short": (
            f"_Check: this isn't identical to {source_day:%b} {source_day.day}. That plan was "
            f"{len(_blocks(source))} blocks, {s_min} min, {s_tss} TSS; this one is "
            f"{len(_blocks(saved[0]))} blocks, {n_min} min, {n_tss} TSS._"
        ),
    }


def _pick(rows: list[dict[str, Any]], which: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if len(rows) == 1:
        return rows[0], None
    return None, {
        "error": f"ambiguous_{which}",
        "detail": f"Several sessions match. Call again with {which}_plan_id.",
        "candidates": [{k: r.get(k) for k in ("id", "planned_date", "sport", "title", "status")} for r in rows],
    }


def _row_by_id(db: Any, athlete_id: str, plan_id: Any) -> dict[str, Any] | None:
    res = (
        db.table("training_plans").select("*").eq("id", str(plan_id)).eq("athlete_id", athlete_id)
        .maybe_single().execute()
    )
    return res.data if res and res.data else None


def copy_planned_workout(db: Any, athlete_id: str, args: dict[str, Any]) -> dict[str, Any]:
    """Put a planned session (done or not) on another day exactly as it was planned. An open
    session of the same sport there is replaced in place unless keep_existing is set."""
    today = athlete_local_date(db, athlete_id)
    try:
        target_day = parse_coach_date(str(args.get("target_date") or ""))
        source_day = parse_coach_date(str(args["source_date"])) if args.get("source_date") else None
    except ValueError as e:
        return {"error": f"invalid date: {e}"}
    if target_day < today:
        return {"error": f"target_date {target_day.isoformat()} is in the past; check source_date and target_date aren't swapped."}

    if args.get("source_plan_id"):
        source = _row_by_id(db, athlete_id, args["source_plan_id"])
        if not source:
            return {"error": "source_not_found"}
    elif source_day:
        rows = query_planned_workouts(db, athlete_id, source_day, source_day)
        if args.get("sport"):
            rows = [r for r in rows if r.get("sport") == normalize_coach_sport(str(args["sport"]))]
        if not rows:
            return {
                "error": "source_not_found",
                "detail": f"Nothing is planned on {source_day.isoformat()}. Tell the athlete; don't make a session up.",
            }
        source, err = _pick(rows, "source")
        if not source:
            return err or {"error": "source_not_found"}
    else:
        return {"error": "source_date or source_plan_id is required"}

    target: dict[str, Any] | None = None
    if args.get("target_plan_id"):
        target = _row_by_id(db, athlete_id, args["target_plan_id"])
        if not target or _plan_status(target) not in _EDITABLE_PLAN_STATUSES:
            return {"error": "target_not_editable"}
        if str(target.get("planned_date") or "")[:10] != target_day.isoformat():
            return {"error": "target_plan_id is not on target_date"}
    elif args.get("keep_existing") is not True:
        rows = [
            r for r in query_planned_workouts(db, athlete_id, target_day, target_day)
            if r.get("sport") == source.get("sport")
            and _plan_status(r) in _EDITABLE_PLAN_STATUSES
            and r.get("id") != source.get("id")
        ]
        if rows:
            target, err = _pick(rows, "target")
            if not target:
                return err or {"error": "ambiguous_target"}
    if target and target.get("id") == source.get("id"):
        return {"error": "source and target are the same session"}

    minutes, tss = plan_row_length_and_tss(db, athlete_id, source)
    fields = {
        "sport": source.get("sport"),
        "title": source.get("title"),
        "description": source.get("description"),
        "primary_zone": source.get("primary_zone"),
        "structure": copy.deepcopy(source.get("structure") or []),
        "duration_min": minutes,
        "target_tss": tss,
    }
    replaced = target.get("title") if target else None
    try:
        if target:
            res = (
                db.table("training_plans").update({**fields, "status": "modified"})
                .eq("id", str(target["id"])).eq("athlete_id", athlete_id).execute()
            )
        else:
            res = (
                db.table("training_plans")
                .insert({
                    **fields, "athlete_id": athlete_id, "planned_date": target_day.isoformat(),
                    "status": "planned", "generated_by": "astraphe_ai",
                })
                .execute()
            )
    except Exception as e:
        return {"error": f"copy_plan_failed: {e}"}
    saved = (res.data or [None])[0]
    if not saved:
        return {"error": "copy_plan_failed: nothing was saved"}
    if block_signature(saved) != block_signature(source):
        return {"error": "copy_plan_failed: the saved blocks differ from the source"}
    return {
        "status": "copied",
        "identical_blocks": True,
        "plan_id": saved.get("id"),
        "planned_date": target_day.isoformat(),
        "source_date": str(source.get("planned_date") or "")[:10],
        "replaced": replaced,
        "session": describe_session(db, athlete_id, saved),
    }
